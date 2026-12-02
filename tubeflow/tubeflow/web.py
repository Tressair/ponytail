"""Dashboard + JSON-free HTML forms. Bind to localhost only: there is no login (see README)."""
import json
import logging
from pathlib import Path
from urllib.parse import quote

from starlette.applications import Starlette
from starlette.responses import RedirectResponse
from starlette.routing import Mount, Route
from starlette.staticfiles import StaticFiles
from starlette.templating import Jinja2Templates

from . import agents as A, config, db, pipeline as P

log = logging.getLogger("tubeflow")
templates = Jinja2Templates(directory=Path(__file__).parent / "templates")
templates.env.filters["pretty"] = lambda v: json.dumps(v, indent=2, ensure_ascii=False)
AUDIO_EXT = {".wav", ".mp3", ".m4a", ".ogg", ".flac"}
EDITABLE = ["niche", "language", "target_minutes", "video_format", "llm_provider", "tts_provider",
            "tts_voice", "image_provider", "music_path"]


def back(url):
    return RedirectResponse(url, status_code=303)


def job(name):
    return db.jload(db.setting(f"job:{name}"), {})


async def home(request):
    ideas = db.q("SELECT * FROM ideas WHERE status='suggested' ORDER BY score DESC")
    for i in ideas:
        i["evidence"] = db.jload(i["evidence"], {})
    videos = db.q("SELECT * FROM videos ORDER BY id DESC")
    for v in videos:
        v["cost"] = P.cost_summary(v["id"])
    return templates.TemplateResponse(request, "home.html", {
        "ideas": ideas, "videos": videos, "jobs": {n: job(n) for n in ("topics", "strategy", "analytics")},
        "strategy": db.jload(db.setting("strategy"), None), "total": P.cost_summary(),
        "inbox": len(db.q("SELECT hash FROM manual_llm WHERE response IS NULL"))})


async def generate_ideas(request):
    P.run_job("topics", A.topic_researcher, 5)
    return back("/")


async def refresh_strategy(request):
    P.run_job("strategy", A.channel_strategist)
    return back("/")


async def idea_action(request):
    iid, action = int(request.path_params["id"]), request.path_params["action"]
    if action == "approve":
        vid = P.create_video(iid)
        P.start(vid)
        return back(f"/videos/{vid}")
    db.run("UPDATE ideas SET status='rejected' WHERE id=?", iid)
    return back("/")


async def video_page(request):
    vid = int(request.path_params["id"])
    video = db.one("SELECT * FROM videos WHERE id=?", vid)
    if not video:
        return back("/")
    stages = db.q("SELECT * FROM stages WHERE video_id=? ORDER BY rowid", vid)
    out = {s["name"]: db.jload(s["output"]) for s in stages if s["output"]}
    media = lambda p: "/media/" + Path(p).relative_to(config.DATA_DIR / "videos").as_posix() if p else None
    return templates.TemplateResponse(request, "video.html", {
        "video": video, "stages": stages, "out": out, "cost": P.cost_summary(vid), "media": media,
        "steps": P.NAMES, "message": request.query_params.get("msg")})


async def video_action(request):
    vid, action = int(request.path_params["id"]), request.path_params["action"]
    form = await request.form()
    video = db.one("SELECT * FROM videos WHERE id=?", vid)
    msg = ""
    if action == "run":
        P.start(vid)
    elif action == "rerun" and form.get("stage") in P.NAMES:
        P.reset_from(vid, form["stage"])
        P.start(vid)
    elif action == "script":
        try:
            P.save_edited_script(vid, json.loads(form["script"]))
            P.start(vid)
        except (ValueError, json.JSONDecodeError) as e:
            msg = f"Script not saved: {e}"
    elif action == "voice":
        upload = form["audio"]
        ext = Path(upload.filename or "").suffix.lower()
        if ext not in AUDIO_EXT:
            msg = f"Unsupported audio type {ext!r}"
        else:
            d = A.video_dir(vid)
            for old in d.glob("voice_upload.*"):
                old.unlink()
            (d / f"voice_upload{ext}").write_bytes(await upload.read())
            P.reset_from(vid, "voiceover")
            P.start(vid)
    elif action == "approve" and video["status"] == "awaiting_approval":
        db.run("UPDATE videos SET status='approved' WHERE id=?", vid)
    elif action == "reject":
        db.run("UPDATE videos SET status='rejected' WHERE id=?", vid)
    elif action == "publish":
        if form.get("confirm") != "yes":
            msg = "Tick the confirmation box to upload."
        else:
            try:  # explicit, approved-only, synchronous so you see the result
                o = P.outputs(vid)
                res = A.publisher(video, o["seo"], o["assembly"], form.get("privacy", "private"),
                                  form.get("publish_at") or None)
                msg = f"Uploaded: {res['url']}"
            except Exception as e:
                log.exception("publish failed")
                msg = f"Not published: {e}"
    return back(f"/videos/{vid}" + (f"?msg={quote(msg)}" if msg else ""))


async def inbox(request):
    rows = db.q("SELECT * FROM manual_llm WHERE response IS NULL ORDER BY created_at")
    return templates.TemplateResponse(request, "inbox.html", {"rows": rows})


async def inbox_answer(request):
    h = request.path_params["hash"]
    form = await request.form()
    row = db.one("SELECT * FROM manual_llm WHERE hash=?", h)
    if row and form.get("response", "").strip():
        db.run("UPDATE manual_llm SET response=? WHERE hash=?", form["response"].strip(), h)
        if row["video_id"]:
            P.start(row["video_id"])
        else:  # global job: re-run whichever job asked
            {"topics": lambda: P.run_job("topics", A.topic_researcher, 5),
             "strategy": lambda: P.run_job("strategy", A.channel_strategist),
             "analytics": lambda: P.run_job("analytics", A.analytics_agent)}.get(row["task"], lambda: None)()
    return back("/inbox")


async def analytics(request):
    rows = db.q("""SELECT v.id, v.title, v.youtube_id, a.metrics, a.fetched_at FROM videos v
                   JOIN analytics a ON a.id = (SELECT MAX(id) FROM analytics WHERE video_id=v.id)""")
    for r in rows:
        r["metrics"] = db.jload(r["metrics"], {})
    return templates.TemplateResponse(request, "analytics.html", {
        "rows": rows, "rec": db.jload(db.setting("analytics_recommendations"), None), "job": job("analytics")})


async def refresh_analytics(request):
    P.run_job("analytics", A.analytics_agent)
    return back("/analytics")


async def settings(request):
    if request.method == "POST":
        form = await request.form()
        for k in EDITABLE:
            if k in form:
                db.set_setting(k, form[k].strip())
        return back("/settings")
    return templates.TemplateResponse(request, "settings.html", {
        "values": {k: db.setting(k) for k in EDITABLE},
        "secrets": {k: bool(config.env(k)) for k in config.SECRETS},
        "prices": {k: config.env(k) or "not set" for k in
                   ("LLM_PRICE_IN_PER_MTOK", "LLM_PRICE_OUT_PER_MTOK", "TTS_PRICE_PER_MCHAR")},
        "estimate": P.estimate_video_cost()})


def create_app():
    db.conn()
    (config.DATA_DIR / "videos").mkdir(parents=True, exist_ok=True)
    return Starlette(routes=[
        Route("/", home),
        Route("/ideas/generate", generate_ideas, methods=["POST"]),
        Route("/strategy/refresh", refresh_strategy, methods=["POST"]),
        Route("/ideas/{id:int}/{action:str}", idea_action, methods=["POST"]),
        Route("/videos/{id:int}", video_page),
        Route("/videos/{id:int}/{action:str}", video_action, methods=["POST"]),
        Route("/inbox", inbox),
        Route("/inbox/{hash:str}", inbox_answer, methods=["POST"]),
        Route("/analytics", analytics),
        Route("/analytics/refresh", refresh_analytics, methods=["POST"]),
        Route("/settings", settings, methods=["GET", "POST"]),
        Mount("/media", StaticFiles(directory=config.DATA_DIR / "videos")),
    ])
