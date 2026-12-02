"""Configuration: secrets come only from environment variables; editable choices live in the settings table."""
import os
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def _load_dotenv(path=ROOT / ".env"):
    # shortcut: minimal KEY=VALUE parser, no quoting/multiline; swap for python-dotenv if you need those
    if path.exists():
        for line in path.read_text().splitlines():
            if "=" in line and not line.lstrip().startswith("#"):
                k, v = line.split("=", 1)
                os.environ.setdefault(k.strip(), v.strip())


_load_dotenv()

DATA_DIR = Path(os.environ.get("TUBEFLOW_DATA", ROOT / "data")).resolve()
DB_PATH = DATA_DIR / "tubeflow.db"

# Defaults for the user-editable settings (dashboard -> Settings overrides these).
DEFAULTS = {
    "niche": os.environ.get("CHANNEL_NICHE", "surprising science explained simply"),
    "language": os.environ.get("CHANNEL_LANGUAGE", "en"),
    "target_minutes": os.environ.get("TARGET_MINUTES", "3"),
    "video_format": os.environ.get("VIDEO_FORMAT", "16:9"),  # or 9:16
    "llm_provider": os.environ.get("LLM_PROVIDER", "manual"),  # manual | anthropic | openai
    "tts_provider": os.environ.get("TTS_PROVIDER", "flite"),  # flite | manual | openai
    "tts_voice": os.environ.get("TTS_VOICE", "slt"),
    "image_provider": os.environ.get("IMAGE_PROVIDER", "card"),  # card | pexels
    "music_path": os.environ.get("MUSIC_PATH", ""),  # a track YOU hold the rights to
}

# Secret / connection env vars shown (as set / not set, never their values) on the settings page.
SECRETS = ["ANTHROPIC_API_KEY", "OPENAI_API_KEY", "PEXELS_API_KEY", "YOUTUBE_API_KEY",
           "YOUTUBE_CLIENT_ID", "YOUTUBE_CLIENT_SECRET", "YOUTUBE_REFRESH_TOKEN"]


def env(name, default=""):
    return os.environ.get(name, default)


def price(name):
    """USD price from env, or None when unknown. Never assume a paid API is free."""
    v = os.environ.get(name, "")
    return float(v) if v else None
