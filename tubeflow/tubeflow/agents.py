"""The 12 agents. Each takes structured input and returns a JSON-serialisable dict (its stage output)."""
import json
import re
from pathlib import Path

from . import config, db
from .providers import (find_image, ffmpeg, frame_size, llm, parse_json, probe, text_card, tts,
                        wikipedia_pageviews, wikipedia_search, youtube_competition, youtube_metrics,
                        youtube_set_thumbnail, youtube_upload)

WPM = 150  # narration speed used for duration estimates


def video_dir(video_id):
    d = config.DATA_DIR / "videos" / str(video_id)
    d.mkdir(parents=True, exist_ok=True)
    return d


def words(text):
    return re.findall(r"[\w']+", text.lower())


def narration(script):
    return " ".join(s["narration"] for s in script["scenes"])


# 1 ------------------------------------------------------------ Channel Strategist
def channel_strategist():
    """Maintains the content strategy; folds in real analytics recommendations when there are any."""
    perf = db.q("SELECT v.title, a.metrics FROM analytics a JOIN videos v ON v.id=a.video_id ORDER BY a.id DESC LIMIT 20")
    prompt = f"""Niche: {db.setting('niche')}. Language: {db.setting('language')}.
Real channel performance data (may be empty, never invent any): {json.dumps(perf)}
Write a concise content strategy for a faceless educational YouTube channel. Return JSON:
{{"audience": str, "content_pillars": [str], "monetization_notes": str, "avoid": [str],
  "lessons_from_data": str  // "no data yet" if the performance list is empty
}}"""
    strategy = parse_json(llm(prompt, "strategy"))
    db.set_setting("strategy", json.dumps(strategy))
    return strategy


# 2 ------------------------------------------------------------ Trend and Topic Researcher
def topic_researcher(n=5):
    """Proposes ideas, then attaches measured demand/competition evidence. Unmeasured = null, never guessed."""
    taken = [r["title"] for r in db.q("SELECT title FROM ideas")]
    prompt = f"""Niche: {db.setting('niche')}. Strategy: {db.setting('strategy') or 'none yet'}.
Already used or rejected (do not repeat): {json.dumps(taken[-50:])}
Propose {n + 3} specific, evergreen, factual video topics that can be researched on Wikipedia.
Return a JSON list of {{"title": str, "angle": str, "wikipedia_query": str,
  "originality": 1-10, "production_difficulty": 1-10}}"""
    candidates = parse_json(llm(prompt, "topics"))
    ideas = []
    for c in candidates:
        evidence = {"query": c["wikipedia_query"], "originality": c.get("originality"), "production_difficulty": c.get("production_difficulty"),
                    "wikipedia_views_30d": None, "youtube": None, "sources": [], "errors": []}
        try:
            hits = wikipedia_search(c["wikipedia_query"], n=1)
            if hits:
                evidence["sources"] = [hits[0]["url"]]
                evidence["wikipedia_views_30d"] = wikipedia_pageviews(hits[0]["title"])
        except Exception as e:  # research data is optional evidence; record why it's missing
            evidence["errors"].append(f"wikipedia: {e}")
        try:
            evidence["youtube"] = youtube_competition(c["title"])
        except Exception as e:
            evidence["errors"].append(f"youtube: {e}")
        ideas.append((score_idea(evidence), c, evidence))
    ideas.sort(key=lambda t: -t[0])
    for score, c, evidence in ideas[:n]:
        db.run("INSERT INTO ideas(title,angle,score,evidence,created_at) VALUES(?,?,?,?,?)",
               c["title"], c["angle"], score, json.dumps(evidence), db.now())
    return [c["title"] for _, c, _ in ideas[:n]]


def score_idea(ev):
    """0-100. Demand counts only when measured; competition only lowers the score when measured."""
    import math
    s = (ev.get("originality") or 5) * 4 + (10 - (ev.get("production_difficulty") or 5)) * 2
    if ev.get("wikipedia_views_30d"):
        s += min(30, 5 * math.log10(ev["wikipedia_views_30d"] + 1))
    if ev.get("youtube"):
        s -= min(10, 2 * math.log10(ev["youtube"]["total_results"] + 1))
    return round(s, 1)


# 3 ------------------------------------------------------------ Research and Fact-Checking
def researcher(video):
    idea = db.one("SELECT * FROM ideas WHERE id=?", video["idea_id"])
    query = db.jload(idea["evidence"], {}).get("query") or idea["title"]  # titles make poor search queries
    sources = wikipedia_search(query, n=3, lang=db.setting("language") or "en")
    if not sources:
        raise RuntimeError(f"No sources found for {query!r}; edit the topic or add sources manually")
    for i, s in enumerate(sources):
        s["id"] = f"S{i + 1}"
    return {"topic": idea["title"], "angle": idea["angle"], "sources": sources}


def fact_checker(video, research):
    """LLM extracts key claims WITH verbatim quotes; code then verifies each quote exists in the cited source."""
    src_text = "\n\n".join(f"[{s['id']}] {s['title']} ({s['url']})\n{s['text']}" for s in research["sources"])
    prompt = f"""Topic: {research['topic']}. Sources:\n{src_text}\n
List the 8-15 most important factual claims for a video on this topic. Every claim must be supported by
a short VERBATIM quote (copied exactly, 5-25 words) from one source. Note conflicts between sources.
Return JSON: {{"claims": [{{"claim": str, "source": "S1", "quote": str}}], "conflicts": [str]}}"""
    out = parse_json(llm(prompt, "fact_check", video["id"]))
    by_id = {s["id"]: norm(s["text"]) for s in research["sources"]}
    verified, unsupported = [], []
    for c in out.get("claims", []):
        (verified if norm(c.get("quote", "")) and norm(c["quote"]) in by_id.get(c.get("source"), "")
         else unsupported).append(c)
    return {"verified": verified, "unsupported": unsupported, "conflicts": out.get("conflicts", [])}


def norm(t):
    return " ".join(words(t))


# 4 ------------------------------------------------------------ Scriptwriter
def scriptwriter(video, research, facts, notes=""):
    minutes = float(db.setting("target_minutes"))
    prompt = f"""Write an ORIGINAL narration script for a faceless YouTube video.
Topic: {research['topic']} | Angle: {research['angle']} | Language: {db.setting('language')}
Target length: {minutes} minutes = about {int(minutes * WPM)} spoken words.
Use ONLY these verified facts (do not add other factual claims, numbers or dates):
{json.dumps([c['claim'] for c in facts['verified']], indent=1)}
Do not copy sentences from sources; explain in your own words. Open with a strong, honest hook in the
first scene, keep scenes short for retention, end with a clear takeaway. No made-up stats.
{('Editor notes to address: ' + notes) if notes else ''}
Return JSON: {{"scenes": [{{"narration": str, "visual": "concrete stock-photo search query",
  "on_screen_text": "max 6 words"}}]}}"""
    script = parse_json(llm(prompt, "script", video["id"]))
    if not script.get("scenes"):
        raise ValueError("Script has no scenes")
    return script


# 5 ------------------------------------------------------------ Script Editor
def script_editor(video, research, facts, script, max_revisions=2):
    """Checks pacing/repetition/duration; sends the script back to the writer when needed."""
    minutes = float(db.setting("target_minutes"))
    history = []
    for attempt in range(max_revisions + 1):
        est = len(words(narration(script))) / WPM
        duration_ok = abs(est - minutes) / minutes <= 0.25
        prompt = f"""You are a strict script editor. Target {minutes} min; estimated {est:.1f} min.
Verified facts: {json.dumps([c['claim'] for c in facts['verified']])}
Script: {json.dumps(script)}
Check clarity, pacing, repetition, spelling, hook strength, and any factual claim NOT in the verified facts.
Return JSON: {{"approved": bool, "notes": str, "unverified_claims": [str], "script": <improved script, same schema>}}"""
        review = parse_json(llm(prompt, f"script_review_{attempt}", video["id"]))
        script = review.get("script") or script
        history.append({"estimated_minutes": round(est, 2), "approved": review.get("approved"),
                        "notes": review.get("notes"), "unverified_claims": review.get("unverified_claims", [])})
        if review.get("approved") and duration_ok and not review.get("unverified_claims"):
            break
        if attempt < max_revisions:
            notes = (review.get("notes") or "") + ("" if duration_ok else f" Adjust length to ~{int(minutes * WPM)} words.")
            script = scriptwriter(video, research, facts, notes)
    return {"script": script, "reviews": history,
            "estimated_minutes": round(len(words(narration(script))) / WPM, 2)}


# 6 ------------------------------------------------------------ Voiceover
def voiceover(video, script):
    wav = video_dir(video["id"]) / "narration.wav"
    tts(narration(script), wav, video["id"])
    info = probe(wav)
    return {"audio": str(wav), "duration": float(info["format"]["duration"]),
            "provider": db.setting("tts_provider")}


# 7 ------------------------------------------------------------ Visual Production
def visual_producer(video, script):
    d = video_dir(video["id"])
    assets = []
    for i, scene in enumerate(script["scenes"]):
        path, meta = None, None
        try:
            path, meta = find_image(scene["visual"], d / f"scene{i}.jpg", video["id"])
        except Exception as e:  # stock search failing must not stop production; fall back to an owned card
            meta = {"warning": f"stock search failed: {e}"}
        if path:  # put the scene's on-screen text over the licensed photo
            text_card(scene.get("on_screen_text", ""), d / f"scene{i}.png", bg=path)
        else:
            text_card(scene.get("on_screen_text") or scene["visual"], d / f"scene{i}.png")
            meta = {**(meta or {}), "source": "generated title card", "author": "tubeflow",
                    "license": "Original, owned by channel"}
        assets.append({"scene": i, "path": str(d / f"scene{i}.png"), **meta})
    return {"assets": assets}


# 8 ------------------------------------------------------------ Video Editor
def video_editor(video, script, voice, visuals):
    d = video_dir(video["id"])
    total = voice["duration"]
    counts = [max(1, len(words(s["narration"]))) for s in script["scenes"]]
    # shortcut: scene timing is proportional to word count; per-scene TTS would give exact sync
    durs = [total * c / sum(counts) for c in counts]
    w, h = frame_size()
    clips = []
    for i, (a, dur) in enumerate(zip(visuals["assets"], durs)):
        clip = d / f"clip{i}.mp4"
        fade = min(0.4, dur / 4)
        ffmpeg("-loop", "1", "-t", f"{dur:.3f}", "-i", a["path"], "-vf",
               f"scale={w}:{h}:force_original_aspect_ratio=decrease,pad={w}:{h}:(ow-iw)/2:(oh-ih)/2,"
               f"fps=30,format=yuv420p,fade=in:d={fade:.2f},fade=out:st={dur - fade:.3f}:d={fade:.2f}",
               "-c:v", "libx264", "-preset", "veryfast", "-tune", "stillimage", clip)
        clips.append(clip)
    (d / "clips.txt").write_text("".join(f"file '{c.name}'\n" for c in clips))
    srt = d / "subtitles.srt"
    srt.write_text(make_srt(script, durs))
    music = db.setting("music_path")
    out = d / "final.mp4"
    inputs = ["-f", "concat", "-safe", "0", "-i", "clips.txt", "-i", voice["audio"]]
    # relative subtitle path (cwd=d) because the filter syntax breaks on drive letters like C:
    vf = f"subtitles=subtitles.srt:force_style='FontSize={14 if w > h else 10},MarginV=40'"
    if music and Path(music).exists():
        ffmpeg(*inputs, "-stream_loop", "-1", "-i", music, "-filter_complex",
               "[2:a]volume=0.12[m];[1:a][m]amix=inputs=2:duration=first[a]", "-map", "0:v", "-map", "[a]",
               "-vf", vf, "-c:v", "libx264", "-preset", "veryfast", "-c:a", "aac", "-shortest", out, cwd=d)
    else:
        ffmpeg(*inputs, "-map", "0:v", "-map", "1:a", "-vf", vf, "-c:v", "libx264", "-preset", "veryfast",
               "-c:a", "aac", "-shortest", out, cwd=d)
    return {"video": str(out), "subtitles": str(srt), "format": db.setting("video_format"), "size": [w, h]}


def make_srt(script, durs):
    def ts(t):
        return f"{int(t // 3600):02}:{int(t % 3600 // 60):02}:{int(t % 60):02},{int(t * 1000 % 1000):03}"
    cues, t = [], 0.0
    for scene, dur in zip(script["scenes"], durs):
        ws = scene["narration"].split()
        chunks = [" ".join(ws[i:i + 8]) for i in range(0, len(ws), 8)] or [""]
        for c in chunks:
            step = dur * max(1, len(c.split())) / max(1, len(ws))
            cues.append(f"{len(cues) + 1}\n{ts(t)} --> {ts(t + step)}\n{c}\n")
            t += step
    return "\n".join(cues)


# 9 ------------------------------------------------------------ Thumbnail and SEO
def seo_agent(video, research, script, visuals):
    prompt = f"""Topic: {research['topic']}. Script: {narration(script)[:4000]}
Write YouTube metadata that is compelling but strictly accurate to the script: no clickbait, no claims the
video does not deliver, no ALL CAPS shouting. Return JSON: {{"title": "max 70 chars", "description":
"2-4 short paragraphs + a 'Sources' line", "tags": [up to 12 str], "thumbnail_text": "max 4 words",
"thumbnail_concept": str}}"""
    meta = parse_json(llm(prompt, "seo", video["id"]))
    srcs = "\n".join(f"- {s['title']}: {s['url']}" for s in research["sources"])
    credits = "\n".join(f"- {a['source']} by {a['author']} ({a['license']})"
                        for a in visuals["assets"] if a.get("source", "").startswith("http"))
    meta["description"] = f"{meta['description'].strip()}\n\nSources:\n{srcs}" + (
        f"\n\nImage credits:\n{credits}" if credits else "")
    thumb = video_dir(video["id"]) / "thumbnail.png"
    text_card(meta["thumbnail_text"], thumb, size=(1280, 720), bg=visuals["assets"][0]["path"])
    meta["thumbnail"] = str(thumb)
    db.run("UPDATE videos SET title=? WHERE id=?", meta["title"], video["id"])
    return meta


# 10 ----------------------------------------------------------- Quality Control
def quality_control(video, research, facts, review, voice, visuals, edit, seo):
    checks = []  # (name, ok, critical, detail)

    def check(name, ok, critical, detail=""):
        checks.append({"check": name, "ok": bool(ok), "critical": critical, "detail": detail})

    for label, p in [("narration audio", voice["audio"]), ("final video", edit["video"]),
                     ("subtitles", edit["subtitles"]), ("thumbnail", seo["thumbnail"])]:
        check(f"{label} exists", Path(p).exists() and Path(p).stat().st_size > 0, True, p)
    info = probe(edit["video"]) or {"streams": [], "format": {}}
    kinds = {s["codec_type"] for s in info["streams"]}
    check("video has video+audio streams", {"video", "audio"} <= kinds, True, str(sorted(kinds)))
    vs = next((s for s in info["streams"] if s["codec_type"] == "video"), {})
    check("resolution matches format", [vs.get("width"), vs.get("height")] == edit["size"], True,
          f"{vs.get('width')}x{vs.get('height')}")
    dur = float(info["format"].get("duration", 0))
    check("video length matches narration", abs(dur - voice["duration"]) < 1.5, True,
          f"{dur:.1f}s video vs {voice['duration']:.1f}s audio")
    target = float(db.setting("target_minutes")) * 60
    check("duration near target", abs(dur - target) / target <= 0.35, False, f"{dur:.0f}s vs {target:.0f}s target")
    vol = mean_volume(voice["audio"])
    check("narration not silent", vol is not None and vol > -45, True, f"mean volume {vol} dB")
    check("subtitles non-empty", Path(edit["subtitles"]).exists() and "-->" in Path(edit["subtitles"]).read_text(), True)
    unlicensed = [a["scene"] for a in visuals["assets"] if not (a.get("license") and a.get("source"))]
    check("every asset has source + license", not unlicensed, True, f"missing on scenes {unlicensed}" if unlicensed else "")
    check("research has verified claims", len(facts["verified"]) >= 3, True,
          f"{len(facts['verified'])} verified, {len(facts['unsupported'])} unsupported")
    last = review["reviews"][-1] if review["reviews"] else {}
    check("editor found no unverified claims", not last.get("unverified_claims"), True,
          "; ".join(last.get("unverified_claims", [])))
    check("editor approved script", last.get("approved"), False, last.get("notes", ""))
    overlap = copied_fraction(narration(review["script"]), [s["text"] for s in research["sources"]])
    check("script is original (low verbatim overlap)", overlap < 0.15, True, f"{overlap:.0%} of 8-word runs copied")
    title = seo["title"]
    check("title length 1-100", 0 < len(title) <= 100, True, f"{len(title)} chars")
    check("description <= 5000 chars", len(seo["description"]) <= 5000, True)
    check("tags total <= 500 chars", len(",".join(seo["tags"])) <= 500, True)
    caps = sum(c.isupper() for c in title) / max(1, sum(c.isalpha() for c in title))
    bait = [p for p in ("you won't believe", "shocking", "gone wrong", "100%", "!!!") if p in title.lower()]
    check("title not clickbait", caps < 0.5 and not bait, False, ", ".join(bait))
    passed = all(c["ok"] for c in checks if c["critical"])
    return {"passed": passed, "checks": checks}


def mean_volume(path):
    import subprocess
    r = subprocess.run(["ffmpeg", "-hide_banner", "-i", str(path), "-af", "volumedetect", "-f", "null", "-"],
                       capture_output=True, text=True)
    m = re.search(r"mean_volume: (-?[\d.]+) dB", r.stderr)
    return float(m.group(1)) if m else None


def copied_fraction(text, sources, n=8):
    """Share of the script's n-word runs that appear verbatim in any source."""
    def grams(t):
        w = words(t)
        return {" ".join(w[i:i + n]) for i in range(len(w) - n + 1)}
    mine = grams(text)
    theirs = set().union(*(grams(s) for s in sources)) if sources else set()
    return len(mine & theirs) / len(mine) if mine else 0.0


# 11 ----------------------------------------------------------- Publishing
def publisher(video, seo, edit, privacy="private", publish_at=None):
    if video["status"] != "approved":
        raise PermissionError("Refusing to publish: video is not approved by you")
    yt = youtube_upload(edit["video"], seo, privacy, publish_at or None)
    youtube_set_thumbnail(yt, seo["thumbnail"])
    db.run("UPDATE videos SET youtube_id=?, status='published' WHERE id=?", yt, video["id"])
    return {"youtube_id": yt, "url": f"https://youtu.be/{yt}", "privacy": privacy, "publish_at": publish_at}


# 12 ----------------------------------------------------------- Analytics
def analytics_agent():
    """Fetch real metrics for every published video, then ask for recommendations grounded in them."""
    rows = []
    for v in db.q("SELECT id, title, youtube_id FROM videos WHERE youtube_id IS NOT NULL"):
        m = youtube_metrics(v["youtube_id"])
        db.run("INSERT INTO analytics(video_id,metrics,fetched_at) VALUES(?,?,?)", v["id"], json.dumps(m), db.now())
        rows.append({"title": v["title"], **m})
    if not rows:
        return {"videos": [], "recommendations": "No published videos with data yet."}
    prompt = f"""Real YouTube metrics for this channel (do not invent any other numbers): {json.dumps(rows)}
Compare the videos and recommend future topics and concrete improvements. Return JSON:
{{"summary": str, "recommendations": [str], "topic_ideas": [str]}}"""
    rec = parse_json(llm(prompt, "analytics"))
    db.set_setting("analytics_recommendations", json.dumps(rec))
    return {"videos": rows, "recommendations": rec}
