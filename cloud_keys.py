"""Order key candidates using the production usage ledger."""
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime

KEY_SWEEP_EXHAUSTED = 75
READER_COOLDOWN = 76
READER_RETRY_DELAYS = (180, 300, 600)


def reader_retry_delay(sweep_count, group):
    """Return bounded, staggered waits for reader workers sharing the key pool."""
    if not 1 <= sweep_count <= len(READER_RETRY_DELAYS):
        return None
    _, _, number = group.partition("-")
    return READER_RETRY_DELAYS[sweep_count - 1] + (int(number)-1 if number else 0)*25


def independent_google_keys(credentials):
    return [{**row, "quota_group": "key-" + row["id"]} if row["provider"] == "google" else row
            for row in credentials]


def candidates(credentials, route, cloud):
    eligible = [row for row in credentials if row["provider"] == route["provider"]]
    if len(eligible) < 2:
        return eligible
    history = cloud("/worker/key-order", {"model": route["id"]})["last_used"]
    used = {row["credential"]: row["at"] for row in history}
    return sorted(eligible, key=lambda row: used.get(row["id"], 0))


def retry_after(response):
    value = response.headers.get("Retry-After", "").strip()
    if value.isdecimal():
        return min(int(value), 86400)
    if value:
        try:
            date = parsedate_to_datetime(value)
            if date.tzinfo is None:
                date = date.replace(tzinfo=timezone.utc)
            return min(86400, max(0, int((date - datetime.now(timezone.utc)).total_seconds())))
        except (ValueError, TypeError, OverflowError):
            pass
    return 120
