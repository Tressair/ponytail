# TubeFlow: a faceless YouTube production pipeline you stay in control of

TubeFlow runs a team of 12 small agents that take a niche and produce a finished, quality-checked video. You approve it, then upload it through the official YouTube API. Nothing is published without your click, and no key is required to start: the default mode uses a free offline voice and lets you paste LLM answers from any chat assistant you already use.

```
TOPIC DISCOVERY → RESEARCH → FACT CHECK → SCRIPT ⇄ SCRIPT REVIEW → VOICEOVER → VISUALS
→ VIDEO ASSEMBLY → THUMBNAIL & SEO → QUALITY CONTROL → YOUR APPROVAL → YOUTUBE UPLOAD
→ ANALYTICS → STRATEGY IMPROVEMENT
```

## Run it

Requirements: Python 3.10+ and FFmpeg built with `libass` and `libflite` (Ubuntu/Debian `apt install ffmpeg` has both; on macOS, Homebrew's ffmpeg has libass but not flite, so use `TTS_PROVIDER=manual` or `openai` there).

```bash
cd tubeflow
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env          # edit only what you need
python -m tubeflow serve      # open http://127.0.0.1:8000
python -m pytest tests        # 8 end-to-end tests, ~15 s
```

Other commands: `python -m tubeflow ideas`, `python -m tubeflow run <video_id>`, `python -m tubeflow analytics`, `python -m tubeflow youtube-auth`.

## Your first video

1. **Dashboard → Generate 5 ideas.** In manual mode, open **Inbox**, copy the prompt into Claude.ai, ChatGPT, or another assistant, paste the JSON answer back, and submit. Ideas appear with measured evidence: Wikipedia 30-day views, and the YouTube result count when `YOUTUBE_API_KEY` is set. "n/a" means no data. It never means invented demand.
2. **Produce** an idea. Stages then run in the background. Refresh the video page to watch them. In manual mode each LLM stage waits in the Inbox.
3. **Review** the video page: preview, thumbnail, title, description, QC checklist, verified and unsupported claims, sources, and asset licences. You can edit the script JSON, and saving it rebuilds the voice, video, SEO, and QC. You can also upload your own narration.
4. **Approve**, then **Upload** (private by default, with optional scheduling). Uploading needs YouTube OAuth (below) plus a confirmation tick.
5. Later: **Analytics → Fetch** pulls real metrics and asks for recommendations. **Refresh strategy** on the dashboard feeds them back into topic selection.

## Architecture

| File | Role |
|---|---|
| `tubeflow/agents.py` | The 12 agents, one function each, with structured JSON in and out |
| `tubeflow/pipeline.py` | Stage orchestration, resume and retry, script-edit invalidation, background jobs, cost summaries |
| `tubeflow/providers.py` | Swappable providers: LLM, TTS, images, Wikipedia research, YouTube API, FFmpeg |
| `tubeflow/db.py` | SQLite schema and helpers |
| `tubeflow/web.py` + `templates/` | Dashboard (Starlette + Jinja2, plain HTML forms) |
| `tubeflow/config.py` | `.env` loading and defaults. Secrets come only from environment variables |

**Agents.**

1. **Strategist**: content strategy, which takes real analytics into account.
2. **Topic researcher**: ideas with measured scores.
3. **Researcher and fact-checker**: Wikipedia sources. The LLM must quote each claim verbatim, and code checks that the quote really appears in the source. Claims that fail this check are excluded from the script.
4. **Scriptwriter**: uses verified claims only.
5. **Editor**: checks clarity, repetition, spelling, unverified claims, and duration (at 150 wpm). It sends the script back for up to 2 revisions.
6. **Voiceover**.
7. **Visuals**: Pexels photos or generated title cards. Every asset records its source, author, and licence.
8. **Video editor**: FFmpeg with fades, burned-in subtitles, optional music, 16:9 or 9:16.
9. **SEO and thumbnail**: accurate title, description with sources and image credits, tags, and a thumbnail rendered from the concept.
10. **QC**: files present, audio and video streams, resolution, sync, silence, subtitles, licences, verified research, verbatim-copy detection against sources, title, description, and tag limits, and clickbait heuristics. A failed critical check blocks approval.
11. **Publisher**: refuses anything not approved.
12. **Analytics**.

**Reliability.** Every stage stores its status, output, error, and attempt count. A failed stage logs the error to the UI and `data/tubeflow.log`. **Run / retry** resumes at the first unfinished stage, and **Redo from stage** reruns from a stage you pick. Media and the database live in `data/` (git-ignored).

**Moving to PostgreSQL.** The SQL is plain and portable. Swap `sqlite3` for `psycopg` in `db.py` and change the `?` placeholders to `%s`.

**FastAPI note.** This MVP uses Starlette, the ASGI framework FastAPI is built on, because FastAPI could not be installed in the build environment. Moving to FastAPI is a drop-in change (`FastAPI()` instead of `Starlette()`, same routes) if you want auto-generated API docs.

## API keys: all optional

| Key | What it unlocks | Cost |
|---|---|---|
| none | Manual LLM via Inbox, offline flite voice, title-card visuals, Wikipedia research | $0 |
| `ANTHROPIC_API_KEY` | Fully automatic LLM stages | Paid per token (see below) |
| `OPENAI_BASE_URL` + `OPENAI_MODEL` | Any OpenAI-compatible LLM, including **local Ollama for free** | $0 locally, otherwise provider pricing |
| `OPENAI_API_KEY` (+ `TTS_PROVIDER=openai`) | Natural voices in many languages | Paid. Set `TTS_PRICE_PER_MCHAR` |
| `PEXELS_API_KEY` | Free licensed stock photos | Free |
| `YOUTUBE_API_KEY` | Competition data, public stats | Free quota: 10,000 units/day, 100 per search |
| `YOUTUBE_CLIENT_ID/SECRET` + `YOUTUBE_REFRESH_TOKEN` | Upload, scheduling, watch time, subscribers gained | Free quota. An upload costs about 1,600 units |

**YouTube setup.**

1. In Google Cloud Console, create a project.
2. Enable *YouTube Data API v3* and *YouTube Analytics API*.
3. Configure the OAuth consent screen and add yourself as a test user.
4. Create an OAuth client of type *Desktop app* and put its ID and secret in `.env`.
5. Run `python -m tubeflow youtube-auth` and paste the printed refresh token into `.env`.

Uploads from an unverified Google API project are locked to private until Google's audit, and custom thumbnails need a phone-verified channel.

## Expected running costs per ~3-minute video

| Setup | Approx. cost |
|---|---|
| Manual LLM + flite + cards/Pexels | **$0** (your time pasting about 9 prompts) |
| Local Ollama + flite + Pexels | **$0** (your hardware) |
| Claude Haiku 5.5 ($0.10 / $0.50 per M tokens) | about **$0.01** |
| Claude Opus 5.5 ($4 / $20 per M tokens, the default model) | about **$0.40–0.50** |
| + paid TTS | about 2,700 characters × your provider's rate |

These are estimates from assumed token counts. The Settings page shows the estimate for your configuration, and actual usage is recorded per video. Calls with no configured price are shown as "unpriced", never as free. The Claude client turns on Anthropic's server-side refusal fallback (`fallbacks="default"`), so a declined request is retried on a fallback model inside the same call.

## Safety rules built in

- Publishing requires an approved video, an explicit confirmation tick, and configured OAuth. The default privacy is private.
- Research is never fabricated. A claim counts as verified only if its quote is found in the source text. Missing analytics show as unavailable, never estimated.
- The originality check blocks scripts that copy 15% or more of their 8-word runs verbatim from the sources.
- Assets without a source and licence block QC. Music is used only from a path you provide.
- No feature buys or fakes engagement.
- Keys stay in `.env`, which is git-ignored, and the dashboard shows only whether each key is set.
- The dashboard has **no login**. Keep `HOST=127.0.0.1`.

## Not built yet (after the MVP)

- Multiple channels. The data model is single-channel today, and adding a `channel_id` column is the next step.
- AI image or video generation providers. Add them next to `find_image` in `providers.py`.
- Stock video clips, Ken Burns motion, and per-scene TTS for exact subtitle timing. Timing is currently proportional to word count.
- Google Trends data (there is no official API) and impressions or CTR (not exposed by the YouTube APIs; check Studio).
- Dictionary-based spell checking. The LLM editor checks spelling today.
- A persistent job queue. Jobs are in-process threads, and a restart needs a **Retry** click.
- Dashboard login.
