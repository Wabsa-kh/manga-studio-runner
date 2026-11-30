"""Part introductions and endings grounded in accepted narration."""
import re


DEFAULT_EDITORIAL = {"recap": True, "subscribe": True, "intro": "", "outro": "", "credits": "", "cta": ""}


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
    recap = ["Previously. " + prior_tail] if settings.get("recap") and prior_tail else []
    opening = [settings.get("intro","").strip(), *recap]
    outro = settings.get("outro","").strip() or (
        "That wraps up this recap. Thanks for watching." if final else
        "That's it for this part. We'll pick up the story in the next one.")
    closing = [outro, settings.get("credits","").strip()]
    if settings.get("subscribe"):
        closing.append(settings.get("cta", "").strip() or (
            "Subscribe if you'd like to follow more manga recaps." if final else
            "Subscribe if you want to catch the next part."))
    return {"opening":" ".join(filter(None,opening)),"closing":" ".join(filter(None,closing))}
