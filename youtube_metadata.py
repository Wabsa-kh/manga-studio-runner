"""Build YouTube upload metadata from verified release information."""
import re


def clean(value):
    return " ".join(str(value or "").replace("<", "").replace(">", "").split())


def chapters_in_scope(scope):
    return list(dict.fromkeys(chapter for unit in (scope or {}).get("units", [])
                              for value in unit.get("chapters", []) if (chapter := clean(value))))


def coverage(chapters):
    if not chapters:
        return ""
    if all(re.fullmatch(r"\d+(?:\.\d+)?", chapter) for chapter in chapters):
        if len(chapters) == 1:
            return f"Chapter {chapters[0]}"
        return f"Chapters {chapters[0]}–{chapters[-1]}"
    if len(chapters) == 1:
        return chapters[0]
    return f"{chapters[0]} through {chapters[-1]}"


def search_tags(candidates):
    tags, seen, used = [], set(), 0
    for value in candidates:
        tag = clean(value)
        key = tag.casefold()
        cost = len(tag) + (2 if " " in tag else 0) + bool(tags)
        if 1 < len(tag) <= 100 and key not in seen and used + cost <= 500:
            seen.add(key)
            tags.append(tag)
            used += cost
    return tags


def timestamp(seconds):
    hours, remainder = divmod(seconds, 3600)
    minutes, seconds = divmod(remainder, 60)
    return f"{hours}:{minutes:02}:{seconds:02}" if hours else f"{minutes:02}:{seconds:02}"


def upload_snippet(title, part, *, series=None, chapters=(), markers=()):
    title = clean(title)
    split = re.fullmatch(r"(.*?)(?:\s*[|—-]\s*)((?:Manga Recap )?Part[- ]*\d+|Full Manga Recap)", title, re.IGNORECASE)
    series = clean(series or part.get("title") or (split[1] if split else title)) or "Manga recap"
    raw_part = clean(part.get("part"))
    match = re.fullmatch(r"(?:part[- ]*)?(\d+)", raw_part, re.IGNORECASE)
    if not match and split:
        match = re.fullmatch(r"(?:Manga Recap )?Part[- ]*(\d+)", split[2], re.IGNORECASE)
    number = int(match[1]) if match else None
    full = part.get("full_compilation") or bool(split and split[2].lower() == "full manga recap")
    suffix = "Full Manga Recap" if full else f"Part {number}" if number else ""
    if not title:
        title = f"{series} | {suffix}" if suffix else series
    if split and len(title) > 100:
        ending = f" | {split[2]}"
        title = split[1][:100-len(ending)].rstrip() + ending
    elif len(title) > 100:
        title = title[:100].rstrip()

    chapter_range = coverage(chapters)
    if full:
        intro = f"Follow {series} from the opening through the end of this manga recap in one continuous video."
    elif number:
        intro = f"Part {number} of our {series} manga recap, with English narration and manga panels."
    else:
        intro = f"Follow the story of {series} with English narration and manga panels."
    paragraphs = [intro]
    if chapter_range:
        paragraphs.append(f"This video covers {chapter_range}.")
    if len(markers) >= 3:
        paragraphs.append("\n".join(f"{timestamp(seconds)} {clean(label)[:90]}" for seconds, label in markers))
    paragraphs.append("Subscribe for more manga recaps."
                      if full else "Subscribe to follow this story and catch more manga recaps.")
    series_hashtag = "".join(character for character in series if character.isalnum())
    hashtags = ["MangaRecap", "Manga", "MangaExplained", "MangaStory", "EnglishMangaRecap"]
    if 2 <= len(series_hashtag) <= 50 and series_hashtag.casefold() not in {tag.casefold() for tag in hashtags}:
        hashtags.append(series_hashtag)
    if full:
        hashtags.append("FullMangaRecap")
    paragraphs.append(" ".join("#" + tag for tag in dict.fromkeys(hashtags)))
    tags = search_tags([
        series, f"{series} recap", f"{series} manga", f"{series} manga recap",
        f"{series} {suffix}" if suffix else "", f"{series} {chapter_range}" if chapter_range else "",
        "full manga recap" if full else "manga recap series", "manga recap", "manga explained",
        "manga story recap", "English manga recap", "manga summary", "manga narration",
        "manga story explained", "manga storytelling", "manga chapter recap", "manga story in English",
    ])
    return {"title": title, "description": "\n\n".join(paragraphs).encode()[:5000].decode(errors="ignore"),
            "categoryId": "24", "tags": tags}


class MetadataSession:
    """Supply the new snippet to the pinned resumable uploader's session request."""

    def __init__(self, client, snippet):
        self.get = client.get
        self.put = client.put
        self.client = client
        self.snippet = snippet

    def post(self, url, *, json, **kwargs):
        if url == "https://www.googleapis.com/upload/youtube/v3/videos":
            json = {**json, "snippet": self.snippet}
        return self.client.post(url, json=json, **kwargs)
