"""Colab-side isolated task body. Upload immutable output objects and a receipt last."""
import hashlib
from importlib.util import find_spec
import json
import os
import re
import shutil
import subprocess
import sys
import time
import zipfile
from pathlib import Path
from tempfile import TemporaryDirectory

started=time.monotonic()
job_path=Path("/content/vnext-job.json")
job=json.loads(job_path.read_text())
stage=job["kind"]
intake=stage in ("colab_discover","colab_download")
shared=Path("/content/vnext-intake")
workspace=TemporaryDirectory(prefix="chapter-",dir="/content") if intake else None
ROOT=Path(workspace.name) if workspace else Path("/content/vnext")
if intake:
 job_path.unlink()
 shared.mkdir(exist_ok=True)
ROOT.mkdir(exist_ok=True)
with zipfile.ZipFile("/content/vnext-pipeline.zip") as bundle:bundle.extractall(ROOT)
sys.path.insert(0,str(ROOT))
body=job["body"]
source=ROOT/"source";source.mkdir(exist_ok=True)
output=ROOT/"output";output.mkdir(exist_ok=True)
rendering=stage in ("render_written","render_legacy")
provision=["requests","Pillow","numpy","tzdata"]
provision+=["typer","rich","opencv-python-headless"] if stage=="colab_upscale" else ["beautifulsoup4","tqdm","fpdf2","ebooklib"]
if rendering:
 provision=["-r",str(ROOT/"requirements.txt")]
ready=shared/"python-ready"
if not intake or not ready.is_file():
 subprocess.run([sys.executable,"-m","pip","install","-q",*provision],check=True)
 if intake:ready.touch()
if rendering and job.get("accelerator")=="T4" and not find_spec("cupy"):
 try:
  subprocess.run([sys.executable,"-m","pip","install","-q","cupy-cuda12x"],check=True,timeout=120)
 except (OSError,subprocess.SubprocessError):
  print("CUDA camera dependency unavailable. The CPU camera can still render.",flush=True)
packages=[tool for tool in (["rclone","ffmpeg"] if rendering else ["rclone"]) if not shutil.which(tool)]
if packages:
 subprocess.run(["apt-get","update","-qq"],check=True)
 subprocess.run(["apt-get","install","-y","-qq","--no-install-recommends",*packages],check=True)
for name,key in (("source","source_config"),("dest","dest_config")):
 path=ROOT/(name+".conf");path.write_text(job[key]);path.chmod(0o600)

def rclone(name,*args):
 subprocess.run(["rclone","--config",str(ROOT/(name+".conf")),*map(str,args),"--retries","2",
                 "--timeout","45s","--contimeout","20s","--tpslimit","4"],check=True)

def digest(path):
 with path.open("rb") as stream:return hashlib.file_digest(stream,"sha256").hexdigest()

def configure_drives():
 slot=int(body["drive_slot"])
 os.environ.update({"MANGA_RCLONE_CONFIG":job["source_config"],
                    f"MANGA_RCLONE_CONFIG_{slot}":job["dest_config"],
                    f"MANGA_DRIVE_REMOTE_{slot}":job["dest_remote"]})
 for drive,settings in job.get("drives",{}).items():
  os.environ.update({f"MANGA_RCLONE_CONFIG_{drive}":settings["config"],
                     f"MANGA_DRIVE_REMOTE_{drive}":settings["remote"]})
 return slot

from asset_ledger import owner
from cloud_media import Archive, MediaBlocked, StorageHold, DriveTransient, MissingMediaInput

owner.set(job["task"])
slot=configure_drives()
archive=Archive(output,slot)

def publish_receipt(receipt):
 target=archive.destination+"/receipts/"+job["receipt"]+".json"
 archive.call(archive.target,["copyto",str(receipt),target,"--immutable","--checksum"],180)
 print("STUDIO_TASK_RECEIPT "+receipt.read_text(encoding="utf-8"),flush=True)

if rendering:
 from cloud_media import chapter
 from cloud_written_media import render_written
 from manga_bot.core import Attention

 os.environ["STUDIO_RENDER_GPU"]=job.get("accelerator", "")
 os.environ["STUDIO_PANEL_DIRECTION"]=job.get("panel_direction", "1")
 def progress(percent):
  print(f"Colab render progress: {percent}%",flush=True)
 try:
  if stage=="render_written":
   result=render_written(archive,{"inputs":job["inputs"]},body,progress)
  else:
   result=chapter(archive,archive.manifest(body["manifest"]),body,progress)
 except StorageHold:
  print("STUDIO_STORAGE_HOLD",flush=True)
  sys.exit(0)
 except DriveTransient:
  print("STUDIO_DRIVE_RETRY",flush=True)
  sys.exit(0)
 except MissingMediaInput as error:
  print("STUDIO_RENDER_HOLD "+json.dumps({"reason":str(error),"missing_task":error.task_id,"missing_sha256":error.digest}),flush=True)
  sys.exit(0)
 except MediaBlocked as error:
  print("STUDIO_RENDER_HOLD "+json.dumps(str(error)),flush=True)
  sys.exit(0)
 except Attention as error:
  print("STUDIO_RENDER_HOLD "+json.dumps("Media validation: "+str(error)[:400]),flush=True)
  sys.exit(0)
 result.update({"render_backend":"colab" if result.get("source")!="legacy" else "archive",
                "colab_slot":job["colab_slot"], "render_vcpus":len(os.sched_getaffinity(0)),
                "render_runtime":job.get("accelerator", "CPU")})
 receipt=ROOT/"result.json"
 receipt.write_text(json.dumps({"task":job["task"],"render":result}),encoding="utf-8")
 publish_receipt(receipt)
 sys.exit(0)

from PIL import Image
if stage=="colab_upscale":
 from manga_bot.upscale import run,verify
 timings={"bootstrap":round(time.monotonic()-started,1)}
 hashes=body.get("inputs") or [body["sha256"]]
 if not hashes or any(not re.fullmatch(r"[a-f0-9]{64}",h) for h in hashes):raise RuntimeError("Invalid source checksums")
 begin=time.monotonic()
 src="dest" if "inputs" in body and body.get("input_archive")!="legacy" else "source"
 remote=job["dest_remote"]+"manga-studio-vnext" if src=="dest" else "gdrive:manga-studio"
 fetch=ROOT/"upscale-inputs";fetch.mkdir(exist_ok=True)
 listing=ROOT/"upscale-inputs.txt"
 listing.write_text("".join(f"{h[:2]}/{h[2:]}\n" for h in dict.fromkeys(hashes)))
 rclone(src,"copy",f"{remote}/objects",fetch,"--files-from-raw",listing,"--no-traverse","--transfers","5","--checkers","5")
 if any(digest(fetch/h[:2]/h[2:])!=h for h in set(hashes)):raise RuntimeError("Source checksum mismatch")
 for i,h in enumerate(hashes,1):
  incoming=source/f"{i:03}.png"
  os.link(fetch/h[:2]/h[2:],incoming)
 timings["download"]=round(time.monotonic()-begin,1)
 begin=time.monotonic()
 flags={}
 model=body.get("upscale_model")
 if model:
  from animevideo_upscale import ANIME_UPSCALE, run_animevideo
  if model!=ANIME_UPSCALE:raise RuntimeError("Unknown upscale model")
  flags=run_animevideo(source,output,ROOT)
 else:
  run(source,output,ROOT,mode="bw")
 timings["upscale"]=round(time.monotonic()-begin,1)
 files=[]
 for i,h in enumerate(hashes,1):
  file=output/f"{i:03}.png"
  if not verify(source/file.name,file):raise RuntimeError("Invalid upscale")
  files.append(file)
 extra={"scale":4}
 if model:extra["upscale_model"]=model
 if len(hashes)==1:extra["source_sha256"]=hashes[0]
else:
 from manga_bot.ingest import vendor,verified_images
 repo=vendor(shared if intake else ROOT,"downloader");sys.path.insert(0,str(repo))
 from weebcentral_scraper import WeebCentralScraper
 from functools import lru_cache
 from series_inventory import natural_key

 class Scraper(WeebCentralScraper):
  @lru_cache(maxsize=1)
  def get_chapter_images(self,url):
   return super().get_chapter_images(url)

 scraper=Scraper(body["url"],output_dir=str(output),delay=1.5,max_threads=2)
 chapters=scraper.get_chapters()
 if stage=="colab_discover":
  chapters=sorted(chapters,key=lambda item:natural_key(item["name"]))
  catalog=[{"name":item["name"],"url":item["url"].rstrip("/")} for item in chapters]
  if not catalog or len(catalog)>1000:raise RuntimeError("Unsupported chapter catalog")
  receipt=ROOT/"result.json"
  receipt.write_text(json.dumps({"task":job["task"],"chapters":catalog}))
  publish_receipt(receipt)
  sys.exit(0)
 items=[item for item in chapters if item["url"].rstrip("/")==body["chapter_url"].rstrip("/")]
 if len(items)!=1:raise RuntimeError("Requested chapter is not in the series")
 item=items[0]
 urls=scraper.get_chapter_images(item["url"])
 if not urls:raise RuntimeError("No source pages returned")
 count,folder=scraper.download_chapter(item)
 files=sorted(Path(folder)/row["path"] for row in (verified_images(folder,len(urls)) or []))
 if not files:raise RuntimeError("Downloaded chapter did not verify")
 extra={"chapter_url":body["chapter_url"],"chapter":item["name"]}

objects=ROOT/"objects";objects.mkdir(exist_ok=True)
artifacts=[]
for file in files:
 with Image.open(file) as img:
  img.verify()
 h=digest(file)
 path=objects/h[:2]/h[2:]
 path.parent.mkdir(parents=True,exist_ok=True)
 if not path.exists():os.link(file,path)
 artifacts.append({"name":file.name,"sha256":h,"bytes":file.stat().st_size,"object":f"objects/{h[:2]}/{h[2:]}"})
if stage=="colab_upscale":
 begin=time.monotonic()
 from cloud_media import RESERVE
 try:
  target_storage=archive.output_drive(sum(item["bytes"] for item in artifacts)+RESERVE)
 except StorageHold:
  print("STUDIO_STORAGE_HOLD",flush=True)
  sys.exit(0)
 for artifact,h in zip(artifacts,hashes):
  artifact["source_sha256"]=h
  artifact["storage_slot"]=target_storage.dest
  if model:artifact["monochrome"]=flags[artifact["name"]]
 target_storage.call(target_storage.target,["copy",str(objects),target_storage.destination+"/objects",
                     "--immutable","--checksum","--fast-list","--tpslimit","4"],900)
 timings["upload"]=round(time.monotonic()-begin,1)
 extra["timings_seconds"]=timings
else:
 archive.call(archive.target,["copy",str(objects),archive.destination+"/objects",
                              "--immutable","--checksum","--fast-list","--tpslimit","4"],900)
receipt=ROOT/"result.json"
receipt.write_text(json.dumps({"task":job["task"],"drive_slot":body["drive_slot"],"artifacts":artifacts,**extra}))
publish_receipt(receipt)
print("Verified VNext task receipt published.",flush=True)
