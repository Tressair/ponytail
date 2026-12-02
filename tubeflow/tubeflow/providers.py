"""Swappable providers: LLM, text-to-speech, images, research sources, YouTube.

Every external call is explicit, chosen in Settings, and records its usage/cost in the `usage` table.
"""
import hashlib
import json
import logging
import subprocess
import textwrap
from pathlib import Path

import requests
from PIL import Image, ImageDraw, ImageFont

from . import config, db

log = logging.getLogger("tubeflow")
UA = {"User-Agent": "tubeflow/0.1 (personal YouTube production tool)"}


class NeedsInput(Exception):
    """A stage is waiting for the human (manual LLM answer, voice upload, ...)."""


def record_usage(video_id, provider, kind, units, cost):
    db.run("INSERT INTO usage(video_id,provider,kind,units,cost_usd,ts) VALUES(?,?,?,?,?,?)",
           video_id, provider, kind, units, cost, db.now())


def _token_cost(tin, tout):
    pin, pout = config.price("LLM_PRICE_IN_PER_MTOK"), config.price("LLM_PRICE_OUT_PER_MTOK")
    return None if pin is None or pout is None else (tin * pin + tout * pout) / 1e6


# ---------------------------------------------------------------- LLM
def llm(prompt, task, video_id=None):
    """Return the model's text answer. Raises NeedsInput in manual mode until the user pastes an answer."""
    provider = db.setting("llm_provider")
    system = ("You are part of a faceless YouTube production team. Be accurate, original and honest. "
              "Never invent facts, sources, quotes or statistics. Reply with JSON only when asked for JSON.")
    if provider == "manual":
        h = hashlib.sha256(f"{task}\n{prompt}".encode()).hexdigest()[:16]
        row = db.one("SELECT response FROM manual_llm WHERE hash=?", h)
        if row and row["response"]:
            return row["response"]
        if not row:
            db.run("INSERT INTO manual_llm(hash,task,video_id,prompt,created_at) VALUES(?,?,?,?,?)",
                   h, task, video_id, f"{system}\n\n{prompt}", db.now())
        raise NeedsInput(f"Manual LLM answer needed for '{task}' (see Inbox)")

    if provider == "anthropic":
        import anthropic  # installed from requirements.txt; imported lazily so manual mode needs nothing
        client = anthropic.Anthropic()
        model = config.env("ANTHROPIC_MODEL", "claude-opus-5-5")
        # server-side refusal fallback; Haiku has none, so it gets a plain request
        extra = {} if "haiku" in model else {"betas": ["server-side-fallback-2026-07-01"], "fallbacks": "default"}
        resp = client.beta.messages.create(
            model=model, max_tokens=16000, system=system, messages=[{"role": "user", "content": prompt}],
            output_config={"effort": config.env("ANTHROPIC_EFFORT", "medium")}, **extra)
        if resp.stop_reason == "refusal":
            raise RuntimeError(f"Model declined the '{task}' request")
        text = "".join(b.text for b in resp.content if b.type == "text")
        tin, tout = resp.usage.input_tokens, resp.usage.output_tokens
    elif provider == "openai":  # any OpenAI-compatible endpoint: OpenAI, OpenRouter, local Ollama (free)
        r = requests.post(config.env("OPENAI_BASE_URL", "https://api.openai.com/v1") + "/chat/completions",
                          headers={"Authorization": f"Bearer {config.env('OPENAI_API_KEY', 'none')}"},
                          json={"model": config.env("OPENAI_MODEL", "gpt-4o-mini"),
                                "messages": [{"role": "system", "content": system},
                                             {"role": "user", "content": prompt}]}, timeout=600)
        r.raise_for_status()
        data = r.json()
        text = data["choices"][0]["message"]["content"]
        usage = data.get("usage") or {}
        tin, tout = usage.get("prompt_tokens", 0), usage.get("completion_tokens", 0)
    else:
        raise ValueError(f"Unknown LLM provider {provider!r}")
    record_usage(video_id, provider, f"llm:{task}", tin + tout, _token_cost(tin, tout))
    return text


def answer_manual(h, response):
    db.run("UPDATE manual_llm SET response=? WHERE hash=?", response, h)


def parse_json(text):
    """Models often wrap JSON in prose or code fences; take the outermost object/array."""
    starts = [i for i in (text.find("{"), text.find("[")) if i >= 0]
    if not starts:
        raise ValueError("No JSON found in model output")
    start = min(starts)
    end = text.rfind("}" if text[start] == "{" else "]")
    return json.loads(text[start:end + 1])


# ---------------------------------------------------------------- research sources
def _get(url, tries=5, **kw):
    """GET that waits and retries on 429/5xx (Wikimedia rate-limits shared IPs)."""
    import time
    for i in range(tries):
        r = requests.get(url, headers=UA, timeout=30, **kw)
        if r.status_code != 429 and r.status_code < 500:
            return r
        time.sleep(min(30, float(r.headers.get("retry-after") or 2 ** i)))
    r.raise_for_status()
    return r


def wikipedia_search(query, n=3, lang="en"):
    """Free, no key. Returns [{title,url,text}] with up to 8000 chars of plain article text."""
    base = f"https://{lang}.wikipedia.org/w/api.php"
    hits = _get(base, params={
        "action": "query", "list": "search", "srsearch": query, "srlimit": n, "format": "json"}).json()
    out = []
    for h in hits["query"]["search"]:  # full-article extracts are served one page per request
        page = next(iter(_get(base, params={
            "action": "query", "prop": "extracts|info", "inprop": "url", "explaintext": 1,
            "titles": h["title"], "format": "json"}).json()["query"]["pages"].values()))
        out.append({"title": page["title"], "url": page["fullurl"], "text": page.get("extract", "")[:8000]})
    return out


def wikipedia_pageviews(title, lang="en"):
    """Real demand signal: total views over the last 30 days, or None if unavailable."""
    from datetime import date, timedelta
    end, start = date.today() - timedelta(days=1), date.today() - timedelta(days=30)
    url = (f"https://wikimedia.org/api/rest_v1/metrics/pageviews/per-article/{lang}.wikipedia/all-access/user/"
           f"{requests.utils.quote(title.replace(' ', '_'), safe='')}/daily/{start:%Y%m%d}/{end:%Y%m%d}")
    r = _get(url)
    return sum(i["views"] for i in r.json()["items"]) if r.ok else None


def youtube_competition(query):
    """Number of existing YouTube results + top titles (needs YOUTUBE_API_KEY; 100 quota units per call)."""
    key = config.env("YOUTUBE_API_KEY")
    if not key:
        return None
    r = requests.get("https://www.googleapis.com/youtube/v3/search", timeout=30, params={
        "part": "snippet", "q": query, "type": "video", "maxResults": 5, "key": key})
    r.raise_for_status()
    d = r.json()
    return {"total_results": d["pageInfo"]["totalResults"],
            "top_titles": [i["snippet"]["title"] for i in d["items"]]}


# ---------------------------------------------------------------- text-to-speech
def tts(text, out_wav: Path, video_id=None):
    provider = db.setting("tts_provider")
    if provider == "manual":
        uploads = sorted(out_wav.parent.glob("voice_upload.*"))
        if not uploads:
            raise NeedsInput("Upload a narration audio file on the video page (manual voice mode)")
        ffmpeg("-i", uploads[0], "-ac", "1", "-ar", "44100", out_wav)
    elif provider == "flite":  # free, offline, English only, robotic; good for drafts
        txt = out_wav.with_suffix(".txt")
        txt.write_text(text)
        ffmpeg("-f", "lavfi", "-i", f"flite=textfile='{txt}':voice={db.setting('tts_voice') or 'slt'}",
               "-ar", "44100", out_wav)
        record_usage(video_id, "flite", "tts", len(text), 0.0)
    elif provider == "openai":  # OpenAI-compatible /audio/speech, many languages
        r = requests.post(config.env("OPENAI_BASE_URL", "https://api.openai.com/v1") + "/audio/speech",
                          headers={"Authorization": f"Bearer {config.env('OPENAI_API_KEY')}"}, timeout=600,
                          json={"model": config.env("OPENAI_TTS_MODEL", "gpt-4o-mini-tts"),
                                "voice": db.setting("tts_voice") or "alloy", "input": text,
                                "response_format": "wav"})
        r.raise_for_status()
        out_wav.write_bytes(r.content)
        p = config.price("TTS_PRICE_PER_MCHAR")
        record_usage(video_id, "openai", "tts", len(text), None if p is None else len(text) * p / 1e6)
    else:
        raise ValueError(f"Unknown TTS provider {provider!r}")


# ---------------------------------------------------------------- images
def frame_size():
    return (1080, 1920) if db.setting("video_format") == "9:16" else (1920, 1080)


def text_card(text, out: Path, size=None, bg=None):
    """An original title-card image (you own it). Optionally darkened over a background image."""
    w, h = size or frame_size()
    img = Image.new("RGB", (w, h), (18, 24, 38))
    if bg:
        src = Image.open(bg).convert("RGB")
        scale = max(w / src.width, h / src.height)
        src = src.resize((int(src.width * scale) + 1, int(src.height * scale) + 1))
        img.paste(src.crop((0, 0, w, h)))
        img = Image.blend(img, Image.new("RGB", (w, h), (0, 0, 0)), 0.45)
    draw = ImageDraw.Draw(img)
    font = ImageFont.load_default(size=max(40, min(w, h) // 7))
    lines = textwrap.wrap(text, width=max(8, int(w / (font.size * 0.55))))[:6]
    line_h = font.size * 1.25
    y = (h - line_h * len(lines)) / 2
    for line in lines:
        draw.text((w / 2, y), line, font=font, fill="white", anchor="ma", stroke_width=3, stroke_fill="black")
        y += line_h
    img.save(out)
    return out


def find_image(query, out: Path, video_id=None):
    """Returns (path, provenance dict). Every asset carries source + license for QC."""
    if db.setting("image_provider") == "pexels" and config.env("PEXELS_API_KEY"):
        orient = "portrait" if db.setting("video_format") == "9:16" else "landscape"
        r = requests.get("https://api.pexels.com/v1/search", timeout=30,
                         headers={"Authorization": config.env("PEXELS_API_KEY")},
                         params={"query": query, "per_page": 1, "orientation": orient})
        r.raise_for_status()
        photos = r.json()["photos"]
        if photos:
            p = photos[0]
            out.write_bytes(requests.get(p["src"]["large2x"], timeout=60).content)
            record_usage(video_id, "pexels", "image", 1, 0.0)
            return out, {"source": p["url"], "author": p["photographer"],
                         "license": "Pexels License (free to use, no attribution required)"}
    return None, None


# ---------------------------------------------------------------- ffmpeg
def ffmpeg(*args, cwd=None):
    cmd = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", *map(str, args)]
    r = subprocess.run(cmd, capture_output=True, text=True, cwd=cwd)
    if r.returncode:
        raise RuntimeError(f"ffmpeg failed: {r.stderr.strip()[-800:]}")


def probe(path):
    r = subprocess.run(["ffprobe", "-v", "error", "-show_format", "-show_streams", "-of", "json", str(path)],
                       capture_output=True, text=True)
    return json.loads(r.stdout) if r.returncode == 0 else None


# ---------------------------------------------------------------- YouTube (official APIs, OAuth)
def youtube_token():
    cid, secret, refresh = (config.env(k) for k in
                            ("YOUTUBE_CLIENT_ID", "YOUTUBE_CLIENT_SECRET", "YOUTUBE_REFRESH_TOKEN"))
    if not (cid and secret and refresh):
        return None
    r = requests.post("https://oauth2.googleapis.com/token", timeout=30, data={
        "client_id": cid, "client_secret": secret, "refresh_token": refresh, "grant_type": "refresh_token"})
    r.raise_for_status()
    return r.json()["access_token"]


def youtube_upload(video_path, meta, privacy="private", publish_at=None):
    """Resumable upload via YouTube Data API v3. Returns the YouTube video id."""
    token = youtube_token()
    if not token:
        raise RuntimeError("YouTube OAuth is not configured (see README: YouTube setup)")
    status = {"privacyStatus": "private" if publish_at else privacy, "selfDeclaredMadeForKids": False}
    if publish_at:
        status["publishAt"] = publish_at  # YouTube publishes it at this time (RFC 3339)
    body = {"snippet": {"title": meta["title"], "description": meta["description"], "tags": meta["tags"],
                        "categoryId": "27"}, "status": status}  # 27 = Education
    init = requests.post("https://www.googleapis.com/upload/youtube/v3/videos?uploadType=resumable&part=snippet,status",
                         headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
                         json=body, timeout=60)
    init.raise_for_status()
    with open(video_path, "rb") as f:
        up = requests.put(init.headers["Location"], data=f, timeout=3600,
                          headers={"Authorization": f"Bearer {token}", "Content-Type": "video/mp4"})
    up.raise_for_status()
    return up.json()["id"]


def youtube_set_thumbnail(youtube_id, png):
    token = youtube_token()
    with open(png, "rb") as f:  # needs a phone-verified channel; failure is logged, not fatal
        r = requests.post(f"https://www.googleapis.com/upload/youtube/v3/thumbnails/set?videoId={youtube_id}",
                          headers={"Authorization": f"Bearer {token}", "Content-Type": "image/png"}, data=f, timeout=120)
    if not r.ok:
        log.warning("Thumbnail upload failed: %s", r.text[:300])


def youtube_metrics(youtube_id):
    """Real numbers only. Public stats via Data API; watch time/subs via Analytics API when OAuth is set."""
    out = {}
    key, token = config.env("YOUTUBE_API_KEY"), youtube_token()
    auth = {"headers": {"Authorization": f"Bearer {token}"}} if token else {"params": {"key": key}}
    if token or key:
        params = {"part": "statistics", "id": youtube_id, **auth.get("params", {})}
        r = requests.get("https://www.googleapis.com/youtube/v3/videos", params=params,
                         headers=auth.get("headers"), timeout=30)
        r.raise_for_status()
        items = r.json()["items"]
        if items:
            out.update({k: int(v) for k, v in items[0]["statistics"].items()})
    if token:
        from datetime import date
        r = requests.get("https://youtubeanalytics.googleapis.com/v2/reports", timeout=30,
                         headers={"Authorization": f"Bearer {token}"}, params={
                             "ids": "channel==MINE", "startDate": "2005-01-01", "endDate": date.today().isoformat(),
                             "metrics": "views,estimatedMinutesWatched,averageViewDuration,subscribersGained",
                             "filters": f"video=={youtube_id}"})
        if r.ok and r.json().get("rows"):
            names = [c["name"] for c in r.json()["columnHeaders"]]
            out.update(dict(zip(names, r.json()["rows"][0])))
    # Impressions and click-through rate are not exposed by these APIs; read them in YouTube Studio.
    return out
