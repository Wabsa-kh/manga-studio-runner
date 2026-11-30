"""Authorize a fresh local Drive or Colab connection and print its dashboard values."""
import argparse
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

from workers import rclone_path

ROOT=Path(__file__).resolve().parent
SCOPES="openid,https://www.googleapis.com/auth/cloud-platform,https://www.googleapis.com/auth/userinfo.email,https://www.googleapis.com/auth/colaboratory"

def main():
    p=argparse.ArgumentParser()
    p.add_argument("kind",choices=["drive","colab"],nargs="?")
    p.add_argument("name",nargs="?")
    p.add_argument("--cloud-slot",choices=("auto",*(str(slot) for slot in range(2,9))))
    p.add_argument("--remote-login",action=argparse.BooleanOptionalAction,default=None,
                   help="Authorize from another device")
    p.add_argument("--desktop",action="store_true",help="Register the connection with the desktop studio")
    args=p.parse_args()
    kind=args.kind or input("Connect a Drive or Colab account (drive/colab): ").strip().lower()
    desktop=None
    desktop_slot=None
    if args.desktop:
        if kind not in ("drive","colab") or args.cloud_slot:
            p.error("Use a Drive or Colab profile with one destination.")
        desktop=ROOT/".private/desktop/connections.json"
        if not desktop.is_file():raise SystemExit("Start the desktop studio setup first.")
        current=json.loads(desktop.read_text(encoding="utf-8-sig"))
        group="drives" if kind=="drive" else "colab"
        available=[str(slot) for slot in (2,3,4) if str(slot) not in current.get(group,{})]
        if not available:raise SystemExit("All desktop "+kind+" slots are assigned.")
        desktop_slot=input("Choose desktop slot ("+", ".join(available)+"): ").strip()
        if desktop_slot not in available:p.error("Choose an available desktop slot.")
    name=args.name or input("Profile name, for example drive-2 or colab-2: ").strip()
    if kind not in ("drive","colab") or not name or not all(c.isascii() and (c.isalnum() or c in "-_") for c in name):
        p.error("Use drive or colab and a profile name with letters, numbers, dashes, or underscores.")
    directory=ROOT/".private"/"connections"
    directory.mkdir(parents=True,exist_ok=True)
    file=directory/(name+(".conf" if kind=="drive" else ".json"))
    if file.exists():
        raise SystemExit("That profile already exists. Use a new profile name.")
    remote_login=args.remote_login if args.remote_login is not None else (
        args.kind is None and input("Sign in from another device? [y/N] ").strip().lower()=="y")
    if kind=="drive":
        executable=rclone_path()
        if not executable:raise SystemExit("Install rclone before connecting Drive.")
        with tempfile.TemporaryDirectory(prefix="vnext-drive-") as temporary:
            candidate=Path(temporary)/"rclone.conf"
            if remote_login:
                print("Create a Drive remote named",name,"and answer No when asked to open the browser.")
                subprocess.run([executable,"--config",str(candidate),"config"],check=True)
            else:
                subprocess.run([executable,"--config",str(candidate),"config","create",name,"drive","scope","drive"],check=True)
            subprocess.run([executable,"--config",str(candidate),"about",name+":","--json"],check=True,capture_output=True)
            with file.open("xb") as destination:destination.write(candidate.read_bytes())
        print("Remote name:",name+":")
    else:
        cloud=Path(os.environ.get("LOCALAPPDATA",""))/"Google/Cloud SDK/google-cloud-sdk/lib/gcloud.py"
        if not cloud.is_file():raise SystemExit("Install Google Cloud CLI before connecting Colab.")
        with tempfile.TemporaryDirectory(prefix="vnext-colab-") as temporary:
            env={**os.environ,"CLOUDSDK_CONFIG":temporary}
            command=[sys.executable,str(cloud),"auth","application-default","login",
                     "--scopes="+SCOPES,"--disable-quota-project"]
            if remote_login:
                command.append("--no-launch-browser")
            subprocess.run(command,env=env,check=True)
            raw=(Path(temporary)/"application_default_credentials.json").read_bytes()
            if not json.loads(raw).get("refresh_token"):
                raise SystemExit("Google did not grant offline authorization.")
            with file.open("xb") as destination:destination.write(raw)
    print("Credential file path:",file)
    if desktop:
        current=json.loads(desktop.read_text(encoding="utf-8-sig"))
        entries=current.setdefault(group,{})
        if desktop_slot in entries:raise SystemExit("The slot was allocated during authorization. Profile remains saved.")
        entries[desktop_slot]={"config":str(file),"remote":name+":"} if kind=="drive" else str(file)
        candidate=desktop.with_suffix(".candidate.json")
        candidate.write_text(json.dumps(current,indent=2),encoding="utf-8")
        candidate.replace(desktop)
        print("Saved desktop slot",desktop_slot,". New workers use it after a studio restart.")
        return
    slot=args.cloud_slot
    if slot is None and args.kind is None:
        selected=input("Cloud slot 2–8 or auto (Enter keeps a local profile): ").strip()
        if selected and selected not in {"auto",*(str(n) for n in range(2,9))}:
            raise SystemExit("Profile saved locally. Choose a valid cloud slot to install it.")
        slot=selected or None
    if slot:
        command=[sys.executable,str(ROOT/"register_cloud_profile.py"),kind,str(file),"--slot",str(slot)]
        if kind=="drive":command.extend(["--remote",name+":"])
        subprocess.run(command,check=True)
    else:
        print("Add the profile in the local VNext dashboard using this file path.")

if __name__=="__main__":
    main()
