"""Part introductions and endings grounded in accepted narration."""
import re


DEFAULT_EDITORIAL = {"recap": True, "subscribe": True, "intro": "", "outro": "", "credits": "", "cta": ""}
OPENING_ROLES = ("intro", "recap")
CLOSING_ROLES = ("outro", "credits", "cta")
EDITORIAL_ROLES = OPENING_ROLES + CLOSING_ROLES


def recap_tail(draft):
    sentences = re.split(r"(?<=[.!?])\s+", draft["text"].strip())
    tail = []
    for sentence in reversed(sentences):
        if len((sentence + " " + " ".join(tail)).split())>55:
            break
        tail.insert(0,sentence)
        if len(tail)==2:
            break
    return " ".join(tail)


def part_messages(settings, prior_tail, final):
    segments = part_segments(settings, prior_tail, final)
    return {"opening":" ".join(segments[role] for role in OPENING_ROLES if role in segments),
            "closing":" ".join(segments[role] for role in CLOSING_ROLES if role in segments)}


def part_segments(settings, prior_tail, final):
    recap = "Here's where we left off. " + prior_tail if settings.get("recap") and prior_tail else ""
    outro = settings.get("outro","").strip() or (
        "That wraps up this recap. Thanks for watching." if final else
        "That's it for this part. We'll pick up the story in the next one.")
    cta = settings.get("cta", "").strip() or (
        "Subscribe if you'd like to follow more manga recaps." if final else
        "Subscribe if you want to catch the next part.")
    return {key: text for key, text in {
        "intro": settings.get("intro", "").strip(), "recap": recap,
        "outro": outro if settings.get("include_outro", True) else "",
        "credits": settings.get("credits", "").strip(), "cta": cta if settings.get("subscribe") else "",
    }.items() if text}
