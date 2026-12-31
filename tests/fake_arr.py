"""A stand-in Radarr or Sonarr for the tests: serves canned answers, checks the API key, records requests."""

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

KEY = "arr-test-key"


def start(answers: dict):
    """answers: path (without /api/v3/ and query) -> data. Returns (address, requests seen, stop)."""
    seen = []

    class H(BaseHTTPRequestHandler):
        def do_GET(self):
            path = self.path.split("?")[0].removeprefix("/api/v3/")
            seen.append((self.command, self.path, self.headers.get("X-Api-Key")))
            code = 401 if self.headers.get("X-Api-Key") != KEY else 200 if path in answers else 404
            body = json.dumps(answers.get(path) if code == 200 else {}).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *a):
            pass
    srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return f"http://127.0.0.1:{srv.server_port}", seen, srv.shutdown


def movie(id, folder, tmdb, **kw):
    m = {"id": id, "title": folder.split("/")[-1], "titleSlug": str(tmdb), "path": folder, "tmdbId": tmdb, "monitored": True, "hasFile": True,
         "qualityProfileId": 4, "status": "released", "added": "2024-01-02T00:00:00Z", "youTubeTrailerId": "abc", "alternateTitles": ["x"],
         "ratings": {"imdb": {"value": 8.3}, "rottenTomatoes": {"value": 83}, "metacritic": {"value": 0}},
         "movieFile": {"size": 9_000_000_000, "relativePath": "x.mkv", "dateAdded": "2024-01-03T00:00:00Z", "releaseGroup": "GRP",
                       "quality": {"quality": {"name": "Bluray-1080p"}}, "qualityCutoffNotMet": False}}
    return {**m, **kw}


PROFILES = [{"id": 4, "name": "HD-1080p"}]
