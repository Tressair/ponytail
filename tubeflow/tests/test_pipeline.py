"""End-to-end tests with a scripted fake LLM and fake Wikipedia; FFmpeg, flite TTS and Pillow run for real."""
import json
import threading
import time
from pathlib import Path

import pytest
import requests

from tubeflow import agents as A, config, db, pipeline as P, providers

SOURCE = ("The honey bee is a eusocial flying insect. A colony usually has one queen, thousands of female "
          "worker bees and a smaller number of male drones. Worker bees communicate the location of food "
          "using the waggle dance. Honey bees store honey in hexagonal wax cells. The queen can lay up to "
          "two thousand eggs in a single day during the peak season.")
SCRIPT = {"scenes": [
    {"narration": "Imagine a city of fifty thousand residents with one mother at its center.",
     "visual": "beehive", "on_screen_text": "A city of bees"},
    {"narration": "Bees tell each other where flowers are by dancing a little figure eight.",
     "visual": "bee on flower", "on_screen_text": "The waggle dance"},
    {"narration": "So next time you see a bee, remember it belongs to a remarkably organised society.",
     "visual": "bee closeup", "on_screen_text": "Remember this"}]}
CALLS = []


def fake_llm(prompt, task, video_id=None):
    CALLS.append(task)
    if task == "topics":
        return json.dumps([{"title": f"Bee fact {i}", "angle": "how it works", "wikipedia_query": "bee",
                            "originality": 5 + i % 3, "production_difficulty": 3} for i in range(8)])
    if task == "fact_check":
        return json.dumps({"claims": [
            {"claim": "One queen per colony", "source": "S1", "quote": "A colony usually has one queen"},
            {"claim": "Waggle dance", "source": "S1", "quote": "communicate the location of food using the waggle dance"},
            {"claim": "Wax cells", "source": "S1", "quote": "store honey in hexagonal wax cells"},
            {"claim": "Bees live 50 years", "source": "S1", "quote": "bees can live for fifty years"}],  # fabricated
            "conflicts": []})
    if task == "script":
        return "Here you go:\n```json\n" + json.dumps(SCRIPT) + "\n```"
    if task.startswith("script_review"):
        return json.dumps({"approved": True, "notes": "Tight.", "unverified_claims": []})
    if task == "seo":
        if "fail_seo" in CALLS:
            CALLS.remove("fail_seo")
            raise RuntimeError("simulated provider outage")
        return json.dumps({"title": "How a Bee Colony Organises Itself", "description": "Bees explained.",
                           "tags": ["bees", "science"], "thumbnail_text": "Bee City",
                           "thumbnail_concept": "Close-up bee over honeycomb"})
    raise AssertionError(task)


@pytest.fixture(scope="module")
def env(tmp_path_factory):
    with pytest.MonkeyPatch.context() as mp:
        d = tmp_path_factory.mktemp("data")
        mp.setattr(config, "DATA_DIR", d)
        mp.setattr(config, "DB_PATH", d / "t.db")
        db.reset()
        mp.setattr(A, "llm", fake_llm)
        mp.setattr(A, "wikipedia_search", lambda q, n=3, lang="en": CALLS.append(f"wiki:{q}") or [
            {"title": "Honey bee", "url": "https://en.wikipedia.org/wiki/Honey_bee", "text": SOURCE}])
        mp.setattr(A, "wikipedia_pageviews", lambda t: 12345)
        db.set_setting("target_minutes", "0.25")
        db.set_setting("tts_provider", "flite")
        db.set_setting("image_provider", "card")
        yield d
        db.reset()


@pytest.fixture(scope="module")
def produced(env):
    A.topic_researcher(5)
    idea = db.one("SELECT * FROM ideas ORDER BY score DESC")
    vid = P.create_video(idea["id"])
    CALLS.append("fail_seo")
    P.run(vid)  # fails at seo
    return vid


def test_ideas_have_measured_evidence(produced):
    ideas = db.q("SELECT * FROM ideas")
    assert len(ideas) == 5
    assert json.loads(ideas[0]["evidence"])["wikipedia_views_30d"] == 12345
    assert not any(c.startswith("wiki:Bee fact") for c in CALLS)  # research searches the query, not the title


def test_failure_is_logged_and_retry_skips_done_stages(produced):
    seo = db.one("SELECT * FROM stages WHERE video_id=? AND name='seo'", produced)
    assert seo["status"] == "failed" and "simulated provider outage" in seo["error"]
    assert db.one("SELECT status FROM videos WHERE id=?", produced)["status"] == "failed"
    before = CALLS.count("script")
    P.run(produced)
    assert CALLS.count("script") == before  # completed stages not repeated
    assert db.one("SELECT status FROM videos WHERE id=?", produced)["status"] == "awaiting_approval"


def test_video_output_and_qc(produced):
    out = P.outputs(produced)
    assert out["qc"]["passed"], [c for c in out["qc"]["checks"] if not c["ok"]]
    info = providers.probe(out["assembly"]["video"])
    assert {s["codec_type"] for s in info["streams"]} == {"video", "audio"}
    assert Path(out["seo"]["thumbnail"]).exists()
    assert "Sources:" in out["seo"]["description"]
    # the fabricated quote must not count as verified
    assert [c["claim"] for c in out["fact_check"]["unsupported"]] == ["Bees live 50 years"]


def test_publish_requires_approval(produced):
    video = db.one("SELECT * FROM videos WHERE id=?", produced)
    with pytest.raises(PermissionError):
        A.publisher(video, {}, {})


def test_edit_script_reruns_downstream(produced):
    edited = json.loads(json.dumps(SCRIPT))
    edited["scenes"][0]["narration"] = "A single hive can hold tens of thousands of busy workers and one queen."
    P.save_edited_script(produced, edited)
    assert db.one("SELECT status FROM stages WHERE video_id=? AND name='voiceover'", produced)["status"] == "pending"
    before = CALLS.count("fact_check")
    P.run(produced)
    assert CALLS.count("fact_check") == before
    assert P.outputs(produced)["script_review"]["script"]["scenes"][0]["narration"].startswith("A single hive")
    with pytest.raises(ValueError):
        P.save_edited_script(produced, {"scenes": []})


def test_dashboard_pages(produced):
    import uvicorn
    from tubeflow.web import create_app
    server = uvicorn.Server(uvicorn.Config(create_app(), host="127.0.0.1", port=8765, log_level="warning"))
    t = threading.Thread(target=server.run, daemon=True)
    t.start()
    while not server.started:
        time.sleep(0.05)
    try:
        base = "http://127.0.0.1:8765"
        s = requests.Session()
        s.trust_env = False
        for path in ("/", "/settings", "/inbox", "/analytics", f"/videos/{produced}"):
            r = s.get(base + path)
            assert r.status_code == 200, path
        assert "Bee fact" in s.get(base + "/").text
        page = s.get(f"{base}/videos/{produced}").text
        assert "Approve video" in page and "passed" in page
        assert s.get(f"{base}/media/{produced}/final.mp4").status_code == 200
        s.post(f"{base}/videos/{produced}/approve")
        assert db.one("SELECT status FROM videos WHERE id=?", produced)["status"] == "approved"
        r = s.post(f"{base}/videos/{produced}/publish", data={"confirm": "yes"})
        assert "Not published" in r.text and "not configured" in r.text  # no OAuth in tests
    finally:
        server.should_exit = True
        t.join(5)


def test_manual_llm_mode(env, monkeypatch):
    monkeypatch.setattr(A, "llm", providers.llm)
    db.set_setting("llm_provider", "manual")
    with pytest.raises(providers.NeedsInput):
        A.channel_strategist()
    row = db.one("SELECT * FROM manual_llm WHERE task='strategy'")
    assert "Niche:" in row["prompt"]
    providers.answer_manual(row["hash"], '{"audience": "curious adults", "content_pillars": ["bees"]}')
    assert A.channel_strategist()["audience"] == "curious adults"


def test_originality_and_scoring_helpers():
    assert A.copied_fraction(SOURCE, [SOURCE]) == 1.0
    assert A.copied_fraction("Bees dance to share where flowers are found nearby today.", [SOURCE]) == 0.0
    no_data = A.score_idea({"originality": 5, "production_difficulty": 5})
    assert A.score_idea({"originality": 5, "production_difficulty": 5, "wikipedia_views_30d": 100000}) > no_data
    assert providers.parse_json('Sure! {"a": [1, 2]} hope that helps') == {"a": [1, 2]}
