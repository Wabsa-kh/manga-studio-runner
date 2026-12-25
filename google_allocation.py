"""Keep the Google credentials assigned to Manhwa out of hosted Manga jobs."""

import hashlib
import json
import os


def reserve_for_manhwa():
    reserved = os.getenv("MANHWA_GOOGLE_RESERVATION", "")
    if not reserved:
        return
    allocation = json.loads(reserved)
    digest = set(allocation["keys"])
    projects = set(allocation["projects"])
    raw = json.loads(os.environ["MODEL_CREDENTIALS_JSON"])
    credentials = raw["credentials"]
    kept = [
        row for row in credentials
        if row.get("provider") != "google" or (
            hashlib.sha256(row.get("api_key", "").strip().encode()).hexdigest() not in digest
            and str(row.get("project_id") or "") not in projects
        )
    ]
    active = lambda rows: any(row.get("provider") == "google" and row.get("enabled", True) for row in rows)
    if active(credentials) and not active(kept):
        raise ValueError("The Manhwa reservation leaves no active Google credential for Manga.")
    raw["credentials"] = kept
    os.environ["MODEL_CREDENTIALS_JSON"] = json.dumps(raw)
