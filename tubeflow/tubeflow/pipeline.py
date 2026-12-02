"""Workflow orchestration: each stage saves output + status; retries resume at the first unfinished stage."""
import json
import logging
import threading

from . import agents as A, config, db
from .providers import NeedsInput

log = logging.getLogger("tubeflow")

# name -> function(video, outputs) ; order is the production pipeline up to your approval
STEPS = [
    ("research", lambda v, o: A.researcher(v)),
    ("fact_check", lambda v, o: A.fact_checker(v, o["research"])),
    ("script", lambda v, o: A.scriptwriter(v, o["research"], o["fact_check"])),
    ("script_review", lambda v, o: A.script_editor(v, o["research"], o["fact_check"], o["script"])),
    ("voiceover", lambda v, o: A.voiceover(v, o["script_review"]["script"])),
    ("visuals", lambda v, o: A.visual_producer(v, o["script_review"]["script"])),
    ("assembly", lambda v, o: A.video_editor(v, o["script_review"]["script"], o["voiceover"], o["visuals"])),
    ("seo", lambda v, o: A.seo_agent(v, o["research"], o["script_review"]["script"], o["visuals"])),
    ("qc", lambda v, o: A.quality_control(v, o["research"], o["fact_check"], o["script_review"],
                                          o["voiceover"], o["visuals"], o["assembly"], o["seo"])),
]
NAMES = [n for n, _ in STEPS]
_running = set()
_guard = threading.Lock()


def outputs(video_id):
    return {r["name"]: db.jload(r["output"]) for r in
            db.q("SELECT name, output FROM stages WHERE video_id=? AND status='done'", video_id)}


def set_stage(video_id, name, **cols):
    sets = ", ".join(f"{k}=?" for k in cols)
    db.run(f"UPDATE stages SET {sets}, updated_at=? WHERE video_id=? AND name=?",
           *cols.values(), db.now(), video_id, name)


def create_video(idea_id):
    idea = db.one("SELECT * FROM ideas WHERE id=?", idea_id)
    db.run("UPDATE ideas SET status='approved' WHERE id=?", idea_id)
    vid = db.run("INSERT INTO videos(idea_id,title,created_at) VALUES(?,?,?)", idea_id, idea["title"], db.now())
    for n in NAMES:
        db.run("INSERT INTO stages(video_id,name,updated_at) VALUES(?,?,?)", vid, n, db.now())
    return vid


def run(video_id):
    """Run every unfinished stage in order. Safe to call again after a failure or manual input."""
    with _guard:
        if video_id in _running:
            return
        _running.add(video_id)
    try:
        db.run("UPDATE videos SET status='in_production' WHERE id=?", video_id)
        done = outputs(video_id)
        for name, fn in STEPS:
            if name in done:
                continue
            video = db.one("SELECT * FROM videos WHERE id=?", video_id)
            set_stage(video_id, name, status="running", error=None)
            db.run("UPDATE stages SET attempts=attempts+1 WHERE video_id=? AND name=?", video_id, name)
            try:
                done[name] = fn(video, done)
            except NeedsInput as e:
                set_stage(video_id, name, status="waiting_input", error=str(e))
                db.run("UPDATE videos SET status='waiting_input' WHERE id=?", video_id)
                return
            except Exception as e:
                log.exception("video %s stage %s failed", video_id, name)
                set_stage(video_id, name, status="failed", error=f"{type(e).__name__}: {e}")
                db.run("UPDATE videos SET status='failed' WHERE id=?", video_id)
                return
            set_stage(video_id, name, status="done", output=json.dumps(done[name]))
        status = "awaiting_approval" if done["qc"]["passed"] else "qc_failed"
        db.run("UPDATE videos SET status=? WHERE id=?", status, video_id)
    finally:
        _running.discard(video_id)


def start(video_id):
    """Run in the background so the dashboard stays responsive.
    shortcut: in-process thread, lost on server restart (stage state survives; press Retry). Upgrade to a job queue for many channels."""
    threading.Thread(target=run, args=(video_id,), daemon=True).start()


def reset_from(video_id, name):
    """Mark a stage and everything after it as pending (e.g. after you edit the script)."""
    for n in NAMES[NAMES.index(name):]:
        set_stage(video_id, n, status="pending", output=None, error=None)
    db.run("DELETE FROM manual_llm WHERE video_id=? AND response IS NULL", video_id)  # drop now-stale Inbox prompts


def save_edited_script(video_id, script):
    if not isinstance(script, dict) or not script.get("scenes") or not all(
            isinstance(s, dict) and s.get("narration") for s in script["scenes"]):
        raise ValueError("Script must be {\"scenes\": [{\"narration\": ..., \"visual\": ..., \"on_screen_text\": ...}]}")
    review = outputs(video_id).get("script_review")
    if review is None:
        raise ValueError("Script review has not finished yet")
    review["script"] = script
    review["reviews"].append({"approved": True, "notes": "Edited by you in the dashboard", "unverified_claims": []})
    reset_from(video_id, "voiceover")
    set_stage(video_id, "script_review", status="done", output=json.dumps(review))


def run_job(name, fn, *args):
    """Global jobs (topic discovery, strategy, analytics); status persisted in settings as job:<name>."""
    def go():
        db.set_setting(f"job:{name}", json.dumps({"status": "running", "at": db.now()}))
        try:
            fn(*args)
            state = {"status": "done"}
        except NeedsInput as e:
            state = {"status": "waiting_input", "error": str(e)}
        except Exception as e:
            log.exception("job %s failed", name)
            state = {"status": "failed", "error": f"{type(e).__name__}: {e}"}
        db.set_setting(f"job:{name}", json.dumps({**state, "at": db.now()}))
    threading.Thread(target=go, daemon=True).start()


def cost_summary(video_id=None):
    rows = db.q("SELECT provider, kind, units, cost_usd FROM usage WHERE (? IS NULL OR video_id=?)", video_id, video_id)
    known = sum(r["cost_usd"] for r in rows if r["cost_usd"] is not None)
    unknown = sum(1 for r in rows if r["cost_usd"] is None)
    return {"calls": len(rows), "known_usd": round(known, 4), "calls_with_unknown_price": unknown}


def estimate_video_cost():
    """Rough pre-production estimate from configured prices. Token counts are assumptions, shown as such."""
    minutes = float(db.setting("target_minutes"))
    tin, tout = 45_000 + 4_000 * minutes, 6_000 + 1_500 * minutes  # ~9 LLM calls incl. one revision
    chars = minutes * A.WPM * 6
    pin, pout = config.price("LLM_PRICE_IN_PER_MTOK"), config.price("LLM_PRICE_OUT_PER_MTOK")
    llm_cost = 0.0 if db.setting("llm_provider") == "manual" else (
        None if pin is None or pout is None else (tin * pin + tout * pout) / 1e6)
    tts_p = config.price("TTS_PRICE_PER_MCHAR")
    tts_cost = 0.0 if db.setting("tts_provider") in ("flite", "manual") else (
        None if tts_p is None else chars * tts_p / 1e6)
    return {"assumed_tokens_in": int(tin), "assumed_tokens_out": int(tout), "llm_usd": llm_cost,
            "tts_chars": int(chars), "tts_usd": tts_cost}
