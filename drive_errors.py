"""Classify storage transport errors without exposing private rclone diagnostics."""


def transient_drive_error(details):
    """Return true for temporary API/transport failures, not missing objects."""
    message = details.lower()
    return any(marker in message for marker in (
        "rate limit", "ratelimit", "rate_limit_exceeded", "quota exceeded",
        "quota_exceeded", "user rate limit", "i/o timeout", "connection reset",
        "error 429", "error 500", "error 502", "error 503", "error 504",
        "status code: 429", "status code: 500", "status code: 502",
        "status code: 503", "status code: 504",
    ))
