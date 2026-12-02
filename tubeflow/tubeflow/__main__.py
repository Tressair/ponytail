"""CLI: python -m tubeflow [serve|ideas|run ID|analytics|youtube-auth]"""
import logging
import sys

from . import config


def youtube_auth():
    """One-time OAuth (installed-app, loopback redirect) that prints a refresh token for your .env."""
    import http.server
    import urllib.parse
    import requests
    cid, secret = config.env("YOUTUBE_CLIENT_ID"), config.env("YOUTUBE_CLIENT_SECRET")
    if not (cid and secret):
        sys.exit("Set YOUTUBE_CLIENT_ID and YOUTUBE_CLIENT_SECRET in .env first (see README).")
    redirect = "http://127.0.0.1:8765"
    scopes = " ".join(f"https://www.googleapis.com/auth/{s}" for s in
                      ("youtube.upload", "youtube.readonly", "yt-analytics.readonly"))
    print("Open this URL, sign in with the channel's Google account and allow access:\n")
    print("https://accounts.google.com/o/oauth2/v2/auth?" + urllib.parse.urlencode({
        "client_id": cid, "redirect_uri": redirect, "response_type": "code", "scope": scopes,
        "access_type": "offline", "prompt": "consent"}))
    got = {}

    class H(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            got.update(urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query))
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"Done. You can close this tab.")

    http.server.HTTPServer(("127.0.0.1", 8765), H).handle_request()
    if "code" not in got:
        sys.exit(f"Authorization failed: {got}")
    r = requests.post("https://oauth2.googleapis.com/token", timeout=30, data={
        "code": got["code"][0], "client_id": cid, "client_secret": secret,
        "redirect_uri": redirect, "grant_type": "authorization_code"})
    r.raise_for_status()
    print("\nAdd this line to your .env (keep it secret):\nYOUTUBE_REFRESH_TOKEN=" + r.json()["refresh_token"])


def main(argv):
    config.DATA_DIR.mkdir(parents=True, exist_ok=True)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s",
                        handlers=[logging.StreamHandler(), logging.FileHandler(config.DATA_DIR / "tubeflow.log")])
    cmd = argv[0] if argv else "serve"
    if cmd == "serve":
        import uvicorn
        from .web import create_app
        uvicorn.run(create_app(), host=config.env("HOST", "127.0.0.1"), port=int(config.env("PORT", "8000")))
    elif cmd == "ideas":
        from .agents import topic_researcher
        print("\n".join(topic_researcher(5)))
    elif cmd == "run":
        from . import db, pipeline
        pipeline.run(int(argv[1]))
        print(db.one("SELECT status FROM videos WHERE id=?", int(argv[1])))
    elif cmd == "analytics":
        from .agents import analytics_agent
        print(analytics_agent())
    elif cmd == "youtube-auth":
        youtube_auth()
    else:
        sys.exit(__doc__)


if __name__ == "__main__":
    main(sys.argv[1:])
