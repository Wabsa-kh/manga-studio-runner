"""Enable the private dashboard on this PC's signed-in Tailscale network."""
import json
from pathlib import Path
import re
import shutil
import subprocess

ROOT = Path(__file__).resolve().parent
PORT = 8443
TARGET = "http://127.0.0.1:8767"


def run():
    installed = Path("C:/Program Files/Tailscale/tailscale.exe")
    tool = str(installed) if installed.is_file() else shutil.which("tailscale")
    if not tool:
        raise SystemExit("Install Tailscale for Windows and sign in with your account.")
    status = subprocess.run([tool, "status", "--json"], capture_output=True, check=False, timeout=30)
    data = json.loads(status.stdout or b"{}")
    self_device = data.get("Self") or {}
    name = self_device.get("DNSName", "").rstrip(".").lower()
    login = (data.get("User") or {}).get(str(self_device.get("UserID")), {}).get("LoginName")
    if data.get("BackendState") != "Running" or not re.fullmatch(r"[a-z0-9][a-z0-9.-]*\.ts\.net", name):
        raise SystemExit("Sign in to Tailscale on this PC, then run this shortcut again.")
    if not isinstance(login,str) or not login:
        raise SystemExit("Tailscale did not identify the owner. Private access was left disabled.")
    before = subprocess.run([tool, "serve", "status", "--json"], capture_output=True, timeout=30, check=True)
    web = json.loads(before.stdout or b"{}").get("Web", {})
    host = f"{name}:{PORT}"
    existing = web.get(host)
    if existing:
        if existing.get("Handlers", {}).get("/", {}).get("Proxy") != TARGET:
            raise SystemExit("That private port already serves another app.")
    else:
        result = subprocess.run([tool, "serve", "--bg", f"--https={PORT}", TARGET], timeout=60)
        if result.returncode:
            raise SystemExit("Tailscale Serve needs sign-in or HTTPS approval before setup can continue.")
    after = subprocess.run([tool, "serve", "status", "--json"], capture_output=True, timeout=30, check=True)
    live = json.loads(after.stdout)
    if live.get("AllowFunnel", {}).get(host):
        raise SystemExit("The port has public Funnel access. Remove it before registering the panel.")
    if live.get("Web", {}).get(host, {}).get("Handlers", {}).get("/", {}).get("Proxy") != TARGET:
        raise SystemExit("The private proxy could not be verified.")
    config = ROOT / ".private/desktop/remote.json"
    pending = config.with_suffix(".new")
    pending.write_text(json.dumps({"host":host,"login":login}), encoding="utf-8")
    pending.replace(config)
    print(f"Private dashboard: https://{host}/")
    print("Use the existing desktop operator login on your own Tailscale device.")


if __name__ == "__main__":
    run()
