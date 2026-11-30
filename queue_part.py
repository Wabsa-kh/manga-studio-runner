"""Queue a verified legacy part, including its ordered assembly dependency."""
import argparse
import json
import re
from pathlib import Path
from urllib.error import HTTPError

import requests

def main():
    p=argparse.ArgumentParser()
    p.add_argument("manifest",help="SHA-256 referenced by the legacy latest.json pointer")
    p.add_argument("manga")
    p.add_argument("scope",type=Path,help="Verified legacy part scope.json")
    p.add_argument("--drive",type=int,required=True,choices=(2,3,4))
    args=p.parse_args()
    access=Path(__file__).resolve().parent.parent/"setup-private/vnext-cloud-access.json"
    credentials=json.loads(access.read_text())
    url=credentials["url"].rstrip("/")
    if not re.fullmatch(r"https://[a-z0-9.-]+\.workers\.dev",url):p.error("Invalid dashboard endpoint.")
    scope=json.loads(args.scope.read_text())
    payload={"manifest":args.manifest,"manga":args.manga,"part":scope["id"],"drive_slot":args.drive,
             "units":[unit["id"] for unit in scope["units"]]}
    reply=requests.post(url+"/api/part",auth=("operator",credentials["password"]),
        headers={"Origin":url,"X-Studio-Control":"1"},json=payload,timeout=20,allow_redirects=False)
    reply.raise_for_status()
    print("Queued frozen part",scope["id"],"with",len(reply.json()["dependencies"]),"ordered units.")

if __name__=="__main__":
    main()
