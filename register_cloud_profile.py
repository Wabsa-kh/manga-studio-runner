"""Install an explicitly selected account slot in VNext GitHub secrets."""
import argparse
import configparser
import json
import subprocess
from pathlib import Path

REPO="Wabsa-kh/manga-studio-runner"

def command(args,content=None):
    result=subprocess.run(["gh",*args,"--repo",REPO],input=content,capture_output=True)
    if result.returncode:
        raise SystemExit("GitHub action failed. Check your CLI sign-in and repository permissions.")
    return result.stdout

def main():
    parser=argparse.ArgumentParser()
    parser.add_argument("kind",choices=("drive","colab","pool"))
    parser.add_argument("file",type=Path)
    parser.add_argument("--slot",choices=("auto",*(str(slot) for slot in range(2,9))))
    parser.add_argument("--remote",help="Drive remote name, including the colon")
    parser.add_argument("--replace",action="store_true",help="Replace an existing slot or model pool")
    args=parser.parse_args()
    existing={row["name"] for row in json.loads(command(["secret","list","--json","name"]))}
    if args.kind!="pool" and args.slot=="auto":
        prefix="COLAB_ADC_JSON" if args.kind=="colab" else "MANGA_RCLONE_CONFIG"
        args.slot=next((str(slot) for slot in range(2,9) if f"{prefix}_{slot}" not in existing),None)
        if args.slot is None:
            parser.error("All slots are in use. Select a slot to replace explicitly.")
    raw=args.file.read_bytes()
    if args.kind=="pool":
        parsed=json.loads(raw)
        rows=parsed.get("credentials")
        if not isinstance(rows,list) or not rows or not all({"id","provider","api_key"}<=row.keys() for row in rows):
            parser.error("Use a credentials JSON file with one or more provider records.")
        name="MODEL_CREDENTIALS_JSON"
    elif args.kind=="colab":
        if args.slot is None:parser.error("Select --slot auto or a slot from 2 to 8.")
        row=json.loads(raw)
        if row.get("type")!="authorized_user" or not row.get("refresh_token"):
            parser.error("Use an authorized Google user ADC JSON file.")
        name=f"COLAB_ADC_JSON_{args.slot}"
    else:
        if args.slot is None:parser.error("Select --slot auto or a slot from 2 to 8.")
        if not args.remote or not args.remote.endswith(":"):parser.error("Enter a named remote followed by a colon.")
        config=configparser.ConfigParser(interpolation=None)
        config.read_string(raw.decode("utf-8-sig"))
        if not config.has_section(args.remote[:-1]):parser.error("The selected config does not define that remote.")
        name=f"MANGA_RCLONE_CONFIG_{args.slot}"
    if name in existing and not args.replace:
        parser.error(f"{name} already exists. Choose a different slot or add --replace.")
    command(["secret","set",name],raw)
    if args.kind=="drive":
        command(["variable","set",f"MANGA_DRIVE_REMOTE_{args.slot}","--body",args.remote])
    print(f"{name} installed. The next hosted run can use this account.")

if __name__=="__main__":
    main()
