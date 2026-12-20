"""Source-locked cloud writing through the existing production writer."""
import base64
import json
import time
from pathlib import Path
from tempfile import TemporaryDirectory

import requests
from cloud_keys import candidates, retry_after


class WriterHold(Exception):
    """The writer can resume after a provider cooldown."""

    def __init__(self, message, transient=False):
        super().__init__(message)
        self.transient = transient


class WriterReview(Exception):
    """This input requires operator review."""


class WriterContentRefusal(WriterReview):
    """The image-based request was declined for content."""


def held_writer(exc):
    """Keep transient provider outages eligible for retry in the current session."""
    return "deferred", {"reason": str(exc),
                        "key_sweep_exhausted": not exc.transient}, 300 if exc.transient else 180


def metadata_only(readings):
    """Recognize verified title/credit/blank pages without dropping story art or dialogue."""
    if not readings:
        return False
    for reading in readings:
        if reading.get('story') is not False or reading.get('page_kind') not in ('cover','credit','advertisement','blank'):
            return False
        pages=reading.get('evidence',{}).get('pages',[])
        if not pages or any(page.get('uncertainties') for page in pages):
            return False
        for page in pages:
            for panel in page.get('panels',[]):
                if panel.get('visible_events') or any(text.get('kind')!='metadata' for text in panel.get('texts',[])):
                    return False
    return True


def metadata_receipt(body, readings):
    return {'reason':'Verified metadata-only unit; no story narration is required.',
            'omission':'metadata_only','unit':body['unit'],'chapters':body['chapters'],
            'pages':[reading['page_id'] for reading in readings]}


def process(task, body, credentials, cloud, usage, restore_original):
    from manga_bot.core import Attention, save
    from manga_bot.stages import write_unit

    routes = [
        dict(provider="google", id="gemini-4-hydrogen", rpm=3, rpd=18),
        dict(provider="google", id="gemini-3.8-flash", rpm=2, rpd=12, ledger_only=True),
    ]
    if body.get("prefer_evidence_writer"):
        routes.reverse()
    inputs = {row["id"]: row for row in task["inputs"]}
    current = [inputs[key] for key in body['readings']]
    if metadata_only(current):
        return 'omitted',metadata_receipt(body,current),0
    previous = [inputs[key]["draft"] for key in body["previous"] if key in inputs and "draft" in inputs[key]]
    from series_writing_v9 import ledger
    history = []
    for key in body.get("context_readings", []):
        entry = inputs.get(key, {})
        if "evidence" not in entry:
            continue
        pages, _ = ledger([{"reading": entry["evidence"]}])
        for page in pages:
            history.append({"page_id":page["page_id"],"items":[{k:item[k] for k in ("kind","text","speaker")} for item in page["items"]],"uncertainties":page["uncertainties"]})
    # Keep the nearest preceding evidence intact within a bounded prompt budget.
    context, size = [], 0
    for page in reversed(history):
        size += len(json.dumps(page, ensure_ascii=False))
        if size > 140000:
            break
        context.append(page)
    context.reverse()

    class Provider:
        images_refused = False
        service_unavailable = False

        def generate(self, stage, system, payload, pages, schema, max_tokens, thinking):
            if context:
                payload = {**payload, "preceding_source_evidence": context}
                system += ("\nPreceding source evidence is in original reading order and ends immediately before the current unit. "
                           "Use it to resolve names, ongoing actions, setting and flashbacks. It is background only: never retell it, "
                           "never cite its pages, and never add facts from it to current narration unless supported by current evidence. "
                           "Continue an interrupted event naturally; do not invent links or repeat an introduction.")
            for route in routes:
                if self.images_refused and not route.get("ledger_only"):
                    continue
                try:
                    return self.request(route, system, payload, pages, schema, max_tokens, thinking)
                except WriterContentRefusal:
                    if route.get("ledger_only"):
                        raise WriterReview("Writing was declined using both original pages and the accepted text ledger.") from None
                    self.images_refused = True
                except WriterHold:
                    continue
            raise WriterHold("Gemini image and evidence-only writing routes are temporarily unavailable.",
                             transient=self.service_unavailable)

        def request(self, route, system, payload, pages, schema, max_tokens, thinking):
            parts = [{"text": json.dumps(payload, ensure_ascii=False)}]
            ledger_only = route.get("ledger_only", False)
            if ledger_only:
                system += ("\nIn this request the verified page ledger supplies the source. "
                           "Treat its uncertainties as unresolved. Use only facts supported by cited evidence. "
                           "Keep all page coverage, narration and continuity rules.")
            else:
                for page in pages:
                    parts.extend([{"text": "Original page " + page["page_id"]},
                        {"inlineData": {"mimeType": page["mime"], "data": page["image"]}}])
            if body["unit"] in {"unit-0001","unit-0002"}:
                system += ("\nGive the opening room to breathe. Establish the place, situation and people through "
                           "concrete details the pages establish. Give the first key exchange its own beat before advancing.")
            request = {
                "systemInstruction": {"parts": [{"text": system + """
Keep author-provided recap chapters, previews, bonus scenes and side stories in
their source position. Briefly mark a clear change of purpose in natural spoken
language when needed. A recap refers to past events. A preview does not confirm
future events or update main-story continuity. Preserve useful dialogue and art
in extras. Pure production credits or advertisements can remain metadata.
In spoken narration describe the event or dialogue directly. Avoid production
terms such as the narrator, depicted, off-panel, close-up, the next panel,
the source, and captioned. If the validator flags source commentary, reword
that line as the plain event or dialogue while keeping the same source IDs.
Direct the pacing around the story. Give consequential dialogue, reveals and
turning points their own beats with the details the manga establishes. Compress
repeat actions and routine transitions. Let important information land before
moving scenes. Preserve the original order of reveals and flashbacks.
Write around the situation, not one sentence for every panel. Combine consecutive
visual actions from the same encounter into a flowing account, citing all the
relevant source IDs within the current page beat. Carry the same subject or action naturally into the next page without repeating
the setup. Use complete, conversational sentences. Page IDs keep camera
placement precise; they do not require a new narration sentence for every image.
Use the dialogue's meaning and the character's visible response to carry tension,
humor, relief or surprise. Let the artwork show gestures, minor reactions and
repeated visual details without spelling them out. Give crucial decisions,
consequences and emotional reversals enough room, while using plain spoken English.
Keep factual dialogue and reveals complete. Aim toward the lower end of the
existing word budget when the images already make the action clear. Avoid forced
emotion labels, dramatic embellishment, repetitive transitions or invented motives.
When the manga establishes a new place, a time jump, or a remembered scene,
orient the listener briefly before the next exchange. Let a setup, its reveal,
and a visible reaction land in their shown order. Carry the last established
action into a chapter opening if it actually continues. Keep interrupted events
unresolved until their outcome appears. Write only story narration here.
"""}]},
                "contents": [{"role": "user", "parts": parts}],
                "generationConfig": {
                    "responseMimeType": "application/json", "responseJsonSchema": schema,
                    "maxOutputTokens": min(max_tokens, 12288) if ledger_only else max_tokens,
                    "thinkingConfig": {"thinkingLevel": "low" if ledger_only else thinking},
                },
            }
            if len(json.dumps(request).encode()) > 19_000_000:
                raise WriterReview("Originals exceed the writer request size. Use a smaller ordered unit.")
            held = set()
            for row in candidates(credentials, route, cloud):
                if row["quota_group"] in held:
                    continue
                reserved = cloud("/worker/reserve", usage(task, route, row))["reserved"]
                if not reserved:
                    continue
                started = time.monotonic()
                receipt = {"id": task["id"], "lease": task["lease"], "reservation": reserved}
                try:
                    response = requests.post(
                        f"https://generativelanguage.googleapis.com/v1beta/models/{route['id']}:generateContent",
                        headers={"x-goog-api-key": row["api_key"]}, json=request,
                        timeout=(20, 380), allow_redirects=False,
                    )
                    data = response.json() if response.ok else {}
                except (requests.RequestException, ValueError):
                    cloud("/worker/settle", {**receipt, "status": "unknown",
                        "elapsed_ms": round((time.monotonic() - started) * 1000)})
                    raise WriterReview("Writer acceptance is unknown. Check the request before replaying.") from None
                code = response.status_code
                candidate = (data.get("candidates") or [{}])[0]
                finish = candidate.get("finishReason")
                blocked = bool(data.get("promptFeedback", {}).get("blockReason")) or finish in {
                    "SAFETY", "PROHIBITED_CONTENT", "BLOCKLIST", "RECITATION",
                }
                counts = data.get("usageMetadata", {})
                cloud("/worker/settle", {**receipt, "status": "omitted" if blocked else str(code),
                    "elapsed_ms": round((time.monotonic() - started) * 1000),
                    "retry_seconds": retry_after(response),
                    "input_tokens": counts.get("promptTokenCount"),
                    "output_tokens": (counts.get("candidatesTokenCount") or 0) + (counts.get("thoughtsTokenCount") or 0),
                })
                if blocked:
                    raise WriterContentRefusal("Writer content screening rejected this unit.")
                if code == 429:
                    held.add(row["quota_group"])
                    continue
                if code in (500, 502, 503, 504):
                    self.service_unavailable = True
                    continue
                if code in (401, 403):
                    continue
                if not response.ok:
                    raise WriterReview(f"Writer returned HTTP {code}.")
                raw = "".join(part.get("text", "") for part in candidate.get("content", {}).get("parts", [])
                              if not part.get("thought"))
                try:
                    output = json.loads(raw)
                except ValueError:
                    output = None
                return {"complete": finish == "STOP" and output is not None, "finish": finish,
                        "output": output, "config": {"model": route["id"]}}
            raise WriterHold("Configured Gemini writer capacity is unavailable.")

    from io import BytesIO
    from PIL import Image

    with TemporaryDirectory(prefix="studio-writer-") as temp:
        root = Path(temp)
        if body.get("lead"):
            raw = restore_original(task, {"sha256": body["lead"], "drive_slot": 1, "archive": "legacy"}, root)
            if not raw:
                return "review", {"reason": "Archived continuity handoff could not be verified."}, 0
            previous.insert(0, json.loads(raw))
        pages = []
        for key in body["readings"]:
            result = inputs[key]
            page = result["page_id"]
            if "evidence" not in result:
                save(root / "pages" / (page + ".json"), {"status": "omitted_content_rejection"})
                pages.append({"page_id": page})
                continue
            data = restore_original(task, result, root)
            if data is None:
                return "review", {"reason": "Writer source could not be hash-verified.", "page": page}, 0
            with Image.open(BytesIO(data)) as image:
                mime = Image.MIME[image.format]
            pages.append({"page_id": page, "mime": mime, "image": base64.b64encode(data).decode()})
            save(root / "pages" / (page + ".json"), {
                "reading": result["evidence"], "page_kind": result["page_kind"],
                "story_content_present": result["story"],
            })
        try:
            draft = write_unit(Provider(), root, {"id": body["unit"], "pages": pages,
                               "chapters": body["chapters"]}, previous)
        except WriterHold as exc:
            return held_writer(exc)
        except (WriterReview, Attention) as exc:
            return "review", {"reason": str(exc)[:600]}, 0
    return "done", {"draft": draft, "words": draft["words"], "model": draft["model"]}, 0
