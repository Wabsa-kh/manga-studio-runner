"""Independent probe worker for the local VNext process."""
import configparser
import json
import os
import shutil
import subprocess
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

ROLES = ("probe_drive", "probe_colab", "probe_api")

class ProbeError(ValueError):
    pass

class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None

def fetch(url, headers=None, payload=None):
    req = urllib.request.Request(url, data=payload, headers=headers or {})
    with urllib.request.build_opener(NoRedirect).open(req, timeout=25) as res:
        return json.load(res)

def rclone_path():
    command = shutil.which("rclone")
    if command:
        return command
    packages = Path(os.environ.get("LOCALAPPDATA", "")) / "Microsoft/WinGet/Packages"
    found = sorted(packages.glob("Rclone*/**/rclone.exe"))
    return str(found[-1]) if found else None

def execute(resource):
    path = Path(resource["reference"])
    kind = resource["kind"]
    settings = json.loads(resource["settings"])
    if kind == "drive":
        binary = rclone_path()
        if not binary:
            raise ProbeError("rclone is unavailable.")
        remote = settings["remote"]
        config = configparser.ConfigParser(interpolation=None)
        config.read(path, encoding="utf-8-sig")
        if not config.has_section(remote[:-1]):
            raise ProbeError("The named remote is missing from the selected rclone file.")
        res = subprocess.run([binary, "--config", str(path), "about", remote, "--json",
                              "--retries", "1", "--timeout", "20s"],
                             capture_output=True, timeout=40)
        if res.returncode:
            raise ProbeError("Drive capacity check failed. Verify rclone authorization and the remote name.")
        return {k: v for k, v in json.loads(res.stdout).items() if k in {"total", "used", "free", "trashed"}}
    if kind == "colab":
        from urllib.parse import urlencode
        adc = json.loads(path.read_text(encoding="utf-8-sig"))
        fields = {key: adc[key] for key in ("client_id", "client_secret", "refresh_token")}
        fields["grant_type"] = "refresh_token"
        result = fetch("https://oauth2.googleapis.com/token",
                       {"Content-Type": "application/x-www-form-urlencoded"},
                       urlencode(fields).encode())
        return {"oauth_refresh": bool(result.get("access_token")), "gpu_availability": "not tested"}
    endpoints = {
        "google": "https://generativelanguage.googleapis.com/v1beta/models?pageSize=1",
        "nim": "https://integrate.api.nvidia.com/v1/models",
        "openrouter": "https://openrouter.ai/api/v1/key",
    }
    provider = settings["provider"]
    if provider not in endpoints:
        raise ProbeError("This provider has no configured probe.")
    key = path.read_text(encoding="utf-8-sig").strip()
    header = {"x-goog-api-key": key} if provider == "google" else {"Authorization": "Bearer " + key}
    result = fetch(endpoints[provider], header)
    return {"provider": provider, "quota_group": settings["quota_group"],
            "endpoint_responded": bool(result), "generation_quota": "not tested"}

def run_worker(store, ident, stop, roles=ROLES):
    from render_tasks import execute as execute_render, MediaError, ROLES as MEDIA
    while not stop.is_set():
        task = store.claim(ident, roles)
        if not task:
            stop.wait(2)
            continue
        start = time.monotonic()
        success = False
        heartbeat_stop = threading.Event()
        def heartbeat():
            while not heartbeat_stop.wait(20):
                if not store.renew(task):
                    return
        thread = threading.Thread(target=heartbeat, daemon=True)
        thread.start()
        try:
            output = execute_render(store, task) if task["kind"] in MEDIA else execute(store.resource(task["resource_id"]))
            success = True
        except urllib.error.HTTPError as exc:
            output = {"error": f"Provider returned HTTP {exc.code}."}
        except (ProbeError, MediaError) as exc:
            output = {"error": str(exc)}
        except ValueError:
            output = {"error": "Invalid input, credentials, or provider response."}
        except (OSError, KeyError, subprocess.SubprocessError) as exc:
            output = {"error": type(exc).__name__}
        finally:
            heartbeat_stop.set()
            thread.join()
        output["elapsed_seconds"] = round(time.monotonic() - start, 2)
        store.finish(task, output, success)
