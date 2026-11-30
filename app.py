"""Local Manga Studio dashboard and control API."""
import argparse
import json
import os
import secrets
import sqlite3
import threading
import uuid
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from store import Store
from workers import run_worker
from render_tasks import ROLES as MEDIA_ROLES, enqueue_part, MediaError

ROOT = Path(__file__).resolve().parent

def create_server(store, port):
    nonce = secrets.token_urlsafe(24)
    class Handler(BaseHTTPRequestHandler):
        def reply(self, code, value, html=False):
            body = (value if html else json.dumps(value)).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", ("text/html" if html else "application/json") + "; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def valid_host(self):
            return self.headers.get("Host") == f"127.0.0.1:{self.server.server_port}"

        def do_GET(self):
            if not self.valid_host():
                return self.reply(403, {"error": "Open this local dashboard using 127.0.0.1."})
            if self.path == "/":
                page = (ROOT / "dashboard.html").read_text(encoding="utf-8-sig")
                return self.reply(200, page.replace("__FORM_TOKEN__", nonce), html=True)
            if self.path == "/api/status":
                return self.reply(200, store.snapshot())
            return self.reply(404, {"error": "Page unavailable."})

        def do_POST(self):
            if not self.valid_host() or not secrets.compare_digest(self.headers.get("X-Form-Token", ""), nonce):
                return self.reply(403, {"error": "Refresh the dashboard and try again."})
            try:
                size = int(self.headers.get("Content-Length", "0"))
                if not 0 < size <= 16000:
                    raise ValueError("Invalid request size.")
                data = json.loads(self.rfile.read(size))
                if not isinstance(data, dict):
                    raise ValueError("Expected a resource object.")
                if self.path == "/api/resources":
                    name, kind, reference = (str(data.get(key, "")).strip()
                                             for key in ("name", "kind", "reference"))
                    settings = {key: str(data.get(key, "")).strip()
                                for key in ("remote", "provider", "quota_group")}
                    resource = store.add_resource(name, kind, reference, settings)
                elif self.path == "/api/render":
                    manifest = Path(str(data.get("manifest", "")))
                    if not manifest.is_absolute() or not manifest.is_file():
                        raise MediaError("Enter the full path to a frozen render manifest.")
                    return self.reply(202, {"task": enqueue_part(store, manifest, data.get("archive_resource") or None)})
                elif self.path == "/api/check":
                    resource = str(data.get("resource", ""))
                    row = store.resource(resource)
                    if not row:
                        raise ValueError("Resource is no longer registered.")
                    kind = row["kind"]
                else:
                    return self.reply(404, {"error": "Action unavailable."})
                task = store.enqueue("probe:" + uuid.uuid4().hex, "probe_" + kind, {},
                                     resource=resource, priority=2)
                return self.reply(202, {"task": task})
            except MediaError as exc:
                return self.reply(400, {"error": str(exc)})
            except (OSError, KeyError):
                return self.reply(400, {"error": "Could not read an input file or the manifest is incomplete."})
            except sqlite3.IntegrityError:
                return self.reply(409, {"error": "A resource already uses that name."})
            except (ValueError, TypeError):
                return self.reply(400, {"error": "Check the name, credential path and resource details."})

        def log_message(self, fmt, *args):
            pass
    return ThreadingHTTPServer(("127.0.0.1", port), Handler)

def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--no-browser", action="store_true")
    parser.add_argument("--render-workers", type=int, default=1)
    opts = parser.parse_args()
    if not 0 <= opts.render_workers <= 8:
        parser.error("--render-workers must be between 0 and 8")
    store = Store(ROOT / "state" / "studio.sqlite")
    server = create_server(store, opts.port)
    stop = threading.Event()
    for i in (1, 2):
        threading.Thread(target=run_worker, args=(store, f"probe-{os.getpid()}-{i}", stop), daemon=True).start()
    for i in range(opts.render_workers):
        threading.Thread(target=run_worker, args=(store, f"render-{os.getpid()}-{i+1}", stop, tuple(r for r in MEDIA_ROLES if r!="archive_part")),daemon=True).start()
    threading.Thread(target=run_worker, args=(store, f"archive-{os.getpid()}", stop, ("archive_part",)),daemon=True).start()
    url = f"http://127.0.0.1:{server.server_port}/"
    print(f"Manga Studio VNext is running at {url}", flush=True)
    if not opts.no_browser:
        webbrowser.open(url)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        stop.set()
        server.server_close()

if __name__ == "__main__":
    main()
