"""Run the authenticated SQLite controller and its independent local stage workers."""
import argparse
from contextlib import closing
import json
import os
import secrets
import shutil
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

import requests

from workers import rclone_path

ROOT = Path(__file__).resolve().parent
PRIVATE = ROOT / ".private/desktop"
PORT = 8767
ORIGIN = f"http://127.0.0.1:{PORT}"


def read_json(path):
    return json.loads(path.read_text(encoding="utf-8-sig"))


def credentials():
    path = PRIVATE / "login.json"
    if not path.exists():
        with path.open("x", encoding="utf-8") as file:
            json.dump({"username": "operator", "password": secrets.token_urlsafe(24),
                       "worker_token": secrets.token_urlsafe(32)}, file)
    auth = read_json(path)
    operator = PRIVATE / "operator.txt"
    if not operator.exists():
        lines = ("URL: " + ORIGIN, "Username: operator", "Password: " + auth["password"], "")
        operator.write_text(chr(10).join(lines), encoding="utf-8")
    return auth


def environment(auth):
    config = read_json(PRIVATE / "connections.json")
    env = {
        **os.environ,
        "STUDIO_URL": ORIGIN,
        "STUDIO_OPERATOR_PASSWORD": auth["password"],
        "STUDIO_WORKER_TOKEN": auth["worker_token"],
        "STUDIO_LOCAL_PORT": str(PORT),
        "STUDIO_LOCAL_DB": str(PRIVATE / "studio.sqlite"),
        "PYTHONPATH": str(Path(config["legacy"]).resolve()),
        "MODEL_CREDENTIALS_JSON": Path(config["models"]).read_text(encoding="utf-8-sig"),
    }
    youtube = config.get("youtube")
    if youtube:
        env["YOUTUBE_TOKEN_JSON"] = Path(youtube["token"]).read_text(encoding="utf-8-sig")
        env["YOUTUBE_CHANNEL_ID"] = Path(youtube["channel"]).read_text(encoding="utf-8-sig").strip()
    for slot, item in config.get("drives", {}).items():
        suffix = "" if slot == "1" else "_" + slot
        env["MANGA_RCLONE_CONFIG" + suffix] = Path(item["config"]).read_text(encoding="utf-8-sig")
        env["MANGA_DRIVE_REMOTE" + suffix] = item["remote"]
    for slot, path in config.get("colab", {}).items():
        env["COLAB_ADC_JSON_" + slot] = Path(path).read_text(encoding="utf-8-sig")
    rclone = rclone_path()
    if rclone:
        env["PATH"] = str(Path(rclone).parent) + os.pathsep + env["PATH"]
    env["PATH"] = str(Path(sys.executable).parent) + os.pathsep + env["PATH"]
    return env


def backup_database():
    target = PRIVATE / "backup.tmp.sqlite"
    with closing(sqlite3.connect(PRIVATE / "studio.sqlite", timeout=8)) as active:
        with closing(sqlite3.connect(target)) as backup:
            active.backup(backup)
    os.replace(target, PRIVATE / "backup.sqlite")


def keep_awake(enabled):
    if os.name != "nt":
        return
    import ctypes

    class PowerStatus(ctypes.Structure):
        _fields_ = [("ac", ctypes.c_ubyte), ("flags", ctypes.c_ubyte),
                    ("percent", ctypes.c_ubyte), ("reserved", ctypes.c_ubyte),
                    ("life", ctypes.c_ulong), ("full_life", ctypes.c_ulong)]

    status = PowerStatus()
    on_wall_power = bool(ctypes.windll.kernel32.GetSystemPowerStatus(ctypes.byref(status)) and status.ac == 1)
    # Keep the host available on AC while the queue is open. The display can sleep.
    flags = 0x80000000 | (1 if enabled and on_wall_power else 0)
    ctypes.windll.kernel32.SetThreadExecutionState(flags)


def serve(only, open_dashboard):
    PRIVATE.mkdir(parents=True, exist_ok=True)
    if (PRIVATE / "hosted-owner.json").is_file():
        from hosted_report import view
        view(PRIVATE, credentials(), open_dashboard)
        return
    if not (PRIVATE / "studio.sqlite").is_file():
        raise ValueError("Import the saved production database before starting the studio.")
    auth = credentials()
    try:
        existing = requests.get(ORIGIN + "/api/projects", auth=("operator", auth["password"]), timeout=2)
        if existing.ok:
            print("Manga Studio is already running at " + ORIGIN, flush=True)
            if open_dashboard:
                import webbrowser
                webbrowser.open(ORIGIN)
            return
    except requests.RequestException:
        pass
    env = environment(auth)
    os.environ.update(env)
    from cloud_production import reconcile
    from desktop_projects import assign_projects
    from cloud_runner import cloud

    groups = {
        "reading": {"probe", "read_page"},
        "writing": {"write_unit"},
        "presentation": {"write_editorial"},
        "voice": {"tts", "transcribe"},
        "media": {"render_legacy", "assemble_legacy", "render_written", "assemble_written"},
    }
    if "YOUTUBE_TOKEN_JSON" in env:
        groups["publication"] = {"publish_private"}
    if shutil.which("colab", path=env["PATH"]):
        for slot in (2, 3, 4):
            if "COLAB_ADC_JSON_" + str(slot) in env:
                groups["colab-" + str(slot)] = {"colab_discover", "colab_download", "colab_upscale"}

    with (PRIVATE / "controller.log").open("a", encoding="utf-8") as log:
        server_env = {**os.environ, **{name: env[name] for name in
                      ("STUDIO_LOCAL_DB", "STUDIO_LOCAL_PORT", "STUDIO_OPERATOR_PASSWORD", "STUDIO_WORKER_TOKEN")},
                      "STUDIO_OWNER_PID": str(os.getpid()), "STUDIO_YOUTUBE_READY": str("YOUTUBE_TOKEN_JSON" in env)}
        for secret in ("MODEL_CREDENTIALS_JSON", "YOUTUBE_TOKEN_JSON"):
            server_env.pop(secret, None)
        for secret in [name for name in server_env if name.startswith(("MANGA_RCLONE_CONFIG","COLAB_ADC_JSON"))]:
            server_env.pop(secret)
        server = subprocess.Popen(["node", str(ROOT / "desktop_server.mjs")], env=server_env, cwd=ROOT,
                                  stdout=log, stderr=subprocess.STDOUT)
    children = {}
    cooldowns = {}
    try:
        for _ in range(45):
            if server.poll() is not None:
                raise RuntimeError("Desktop controller could not listen. See controller.log.")
            try:
                check = requests.get(ORIGIN + "/", auth=("operator", auth["password"]), timeout=2)
                check.raise_for_status()
                break
            except requests.RequestException:
                time.sleep(1)
        else:
            raise RuntimeError("Desktop controller startup timed out.")
        assign_projects(PRIVATE / "studio.sqlite")
        print("Manga Studio ready at " + ORIGIN, flush=True)
        if open_dashboard:
            import webbrowser
            webbrowser.open(ORIGIN)
        next_reconcile = 0
        next_backup = 0
        next_power = 0
        while server.poll() is None:
            if only:
                time.sleep(3)
                continue
            now = time.monotonic()
            try:
                if now >= next_power:
                    next_power = now + 30
                    with closing(sqlite3.connect(PRIVATE / "studio.sqlite", timeout=8)) as db:
                        paused = db.execute("SELECT value FROM control WHERE name='paused'").fetchone()[0] == "1"
                        work = db.execute("SELECT 1 FROM task WHERE state IN ('queued','running') LIMIT 1").fetchone()
                    keep_awake(not paused and bool(work))
                if now >= next_backup:
                    next_backup = now + 900
                    backup_database()
                if now >= next_reconcile:
                    next_reconcile = now + 90
                    try:
                        assign_projects(PRIVATE / "studio.sqlite")
                        reconcile(cloud)
                        assign_projects(PRIVATE / "studio.sqlite")
                    except (requests.RequestException, ValueError, sqlite3.OperationalError) as error:
                        print("Project planning will retry:", type(error).__name__, flush=True)
                available = cloud("/worker/ready", {})["kinds"]
                for name, kinds in groups.items():
                    child = children.get(name)
                    if child and child.poll() is None:
                        continue
                    if child:
                        cooldowns[name] = now + (30 if child.returncode == 0 else 180)
                        del children[name]
                    if now < cooldowns.get(name, 0):
                        continue
                    profile = int(name.split("-")[-1]) if name.startswith("colab-") else 0
                    if not any(row["kind"] in kinds and (not profile or row.get("profile") == profile)
                               for row in available):
                        continue
                    values = {**env, "STUDIO_SLOT": "desktop-" + name,
                              "STUDIO_KINDS": ",".join(sorted(kinds)),
                              "STUDIO_COLAB_PROFILE": str(profile), "STUDIO_ACTIVE_MINUTES": "45"}
                    with (PRIVATE / (name + ".log")).open("a", encoding="utf-8") as log:
                        children[name] = subprocess.Popen([sys.executable, "-u", str(ROOT / "cloud_runner.py")],
                            cwd=ROOT, env=values, stdout=log, stderr=subprocess.STDOUT)
            except (requests.RequestException, sqlite3.OperationalError, OSError) as error:
                print("Controller retry scheduled:", type(error).__name__, flush=True)
            time.sleep(10)
        raise RuntimeError("Desktop controller stopped unexpectedly.")
    finally:
        keep_awake(False)
        for child in children.values():
            child.terminate()
        server.terminate()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--serve-only", action="store_true")
    parser.add_argument("--open", action="store_true")
    args = parser.parse_args()
    try:
        serve(args.serve_only, args.open)
    except KeyboardInterrupt:
        pass
