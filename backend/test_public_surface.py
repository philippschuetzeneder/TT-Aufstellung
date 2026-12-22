"""What the public site serves, and season rollover."""

from __future__ import annotations

import threading
import urllib.error
import urllib.request
from datetime import date, datetime
from http.server import ThreadingHTTPServer
from unittest.mock import patch

import pytest

from app import api_auth, player_analysis_service
from app.analysis_service import _player_short_name
from app.refresh_report_email import _subject
from app.web import Handler, static_file
from app.xttv_db_import import get_target_seasons


@pytest.mark.parametrize("path", ["/", "/index.html", "/statistiken.html", "/src/ui/app.mjs", "/src/ui/styles.css"])
def test_ui_files_are_served(path):
    assert static_file(path) is not None


@pytest.mark.parametrize("path", [
    "/backend/app/web.py", "/scripts/post_refresh_smoke.py", "/backend/requirements.txt", "/.env",
    "/src/ui/../../backend/app/web.py", "/src/ui/%2e%2e/%2e%2e/backend/app/web.py", "/scripts/build.mjs",
    "/src/ui", "/nope.html", "/%00", "/xttv-auto-import.html", "/spieltyp-eingabe.html",
])
def test_everything_else_is_hidden(path):
    assert static_file(path) is None


@pytest.fixture()
def port():
    with patch.object(api_auth, "ADMIN_TOKEN", "test-admin-token"):
        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        yield server.server_address[1]
        server.shutdown()


def _status(port, path, method="GET"):
    req = urllib.request.Request(f"http://127.0.0.1:{port}{path}", method=method)
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            return resp.status, resp.read()
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read()


def test_head_answers_without_body(port):
    assert _status(port, "/", "HEAD") == (200, b"")
    assert _status(port, "/health", "HEAD") == (200, b"")


def test_heavy_reads_need_token(port):
    for path in ("analytics/matchup-matrix", "analytics/matchups", "analytics/lineups", "db/match", "spieltyp"):
        assert _status(port, f"/api/{path}")[0] == 401
    assert _status(port, "/api/analytics/players")[0] == 400


def test_bad_input_is_400_not_500(port):
    assert _status(port, "/api/analysis?own_player_ids=1,2&opponent_team=X")[0] == 400


def test_target_seasons_roll_every_october():
    assert get_target_seasons(today=date(2026, 10, 4)) == {"2025/2026", "2024/2025", "2023/2024"}
    assert get_target_seasons(today=date(2026, 12, 22)) == {"2026/2027", "2025/2026", "2024/2025"}
    assert get_target_seasons(today=date(2027, 10, 5)) == {"2027/2028", "2026/2027", "2025/2026"}


def test_leagues_stay_visible_before_first_match_of_new_season():
    rows = [{"league": "421 X 2026/2027", "c": 90}, {"league": "421 X 2025/2026", "c": 90}]

    class Session:
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def execute(self, *a): return self
        def mappings(self): return self
        def all(self): return rows

    with patch.object(player_analysis_service, "SessionLocal", Session), \
            patch.object(player_analysis_service, "current_season", lambda: "2027/2028"):
        leagues = player_analysis_service.list_leagues()["leagues"]
    assert [l["season"] for l in leagues] == ["2026/2027"]


def test_short_name_uses_surname():
    assert _player_short_name("Leonhartsberger Wolfgang") == "Leonhartsberger W."
    assert _player_short_name("Solo") == "Solo"


def test_subject_mentions_rc_updates():
    result = {"ok": True, "summary": {"xttv": {"imported": 0}, "rc": {"imported": 2372}}}
    assert "keine neuen Spielberichte, 2372 RC-Werte aktualisiert" in _subject(result, when=datetime(2026, 12, 21))


def test_operator_pages_open_with_the_token_only(port):
    assert _status(port, "/spieltyp-eingabe.html")[0] == 404
    assert _status(port, "/spieltyp-eingabe.html?admin_token=wrong")[0] == 404
    assert _status(port, "/spieltyp-eingabe.html?admin_token=test-admin-token")[0] == 200


def test_security_headers_on_every_answer(port):
    for path in ("/", "/health", "/nope"):
        try:
            headers = urllib.request.urlopen(f"http://127.0.0.1:{port}{path}", timeout=10).headers
        except urllib.error.HTTPError as exc:
            headers = exc.headers
        assert headers["X-Content-Type-Options"] == "nosniff"
        assert headers["X-Frame-Options"] == "DENY"
    assert "default-src 'self'" in urllib.request.urlopen(f"http://127.0.0.1:{port}/", timeout=10).headers["Content-Security-Policy"]
