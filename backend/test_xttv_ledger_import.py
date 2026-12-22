from datetime import date, datetime, timedelta

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app import xttv_db_import as dbi
from app import xttv_import, xttv_ledger_import as led
from app.db import Base
from app.models import XttvMatch, XttvMeidLedger
from app.xttv_import import XttvBlockedError
from app.xttv_ledger_import import KnownMatch, LedgerImport, LedgerRow, build_blocks
from test_xttv_import_robust import MINIMAL_REPORT_HTML

NOW = datetime(2026, 11, 30, 4, 0)
SEASON = "2026/2027"
# Complete 10:0 report (the shared fixture has its doubles outside the doubles row).
REPORT = (
    MINIMAL_REPORT_HTML.replace("Liga 2025/2026", "Liga 2026/2027")
    .replace("8 : 2", "10 : 0")
    .replace("Pair H</td><td></td>", "Pair H</td><td>(5) 3:1 TA (10) 3:1 TA</td>")
)
NOT_YET = dbi.REPORT_NOT_YET_AVAILABLE


def known(league, *meids, played=date(2026, 11, 28)):
    return [KnownMatch(m, league, played) for m in meids]


@pytest.fixture
def xttv(monkeypatch):
    """Fake XTTV: ``pages`` maps MEID to html or exception, the rest is 'not yet'."""
    pages, asked = {}, []

    def fetch(meid):
        asked.append(meid)
        page = pages.get(meid, NOT_YET)
        if isinstance(page, Exception):
            raise page
        return page, 200, "text/html", f"url{meid}"

    monkeypatch.setattr(led, "fetch_match", fetch)
    monkeypatch.setattr(dbi, "get_target_seasons", lambda **k: frozenset({SEASON}))
    fetch.pages, fetch.asked = pages, asked
    return fetch


def run(matches, ledger=None, **kwargs):
    options = {"season": SEASON, "dry_run": True, "delay": 0, "now": NOW} | kwargs
    return LedgerImport(matches, {} if ledger is None else ledger, **options).run()


def test_blocks_end_where_next_league_starts():
    blocks = build_blocks(known("B", 200, 201) + known("A", 100, 105))
    assert [(b.league, b.start, b.end) for b in blocks] == [("A", 100, 199), ("B", 200, None)]


def test_finds_matches_inside_league_block(xttv):
    """The reported bug: 462271 lies far below the highest known MEID."""
    xttv.pages[462271] = REPORT
    result = run(known("421", *range(462229, 462264)) + known("821", 469032))
    assert result["imported_meids"] == [462271]
    assert result["complete"] is True


def test_league_walk_stops_after_two_empty_rounds(xttv):
    run(known("A", 100) + known("B", 1000))
    assert [m for m in xttv.asked if 100 < m < 990] == list(range(101, 111))


def test_postponed_match_does_not_end_walk(xttv):
    xttv.pages[131] = REPORT
    result = run(known("A", 100, 130) + known("B", 1000))
    assert result["imported_meids"] == [131]


def test_missing_report_is_asked_for_again(xttv):
    ledger = {}
    run(known("A", 100) + known("B", 1000), ledger)
    assert ledger[101].status == led.OPEN
    xttv.pages[101] = REPORT
    result = run(known("A", 100) + known("B", 1000), ledger, now=NOW + timedelta(days=7))
    assert result["imported_meids"] == [101]


def test_backoff_never_becomes_permanent():
    row = LedgerRow(led.OPEN, "ValueError: other game system", attempts=led.FREQUENT_ATTEMPTS, last_checked_at=NOW)
    assert led.is_due(row, NOW + timedelta(days=7)) is False
    assert led.is_due(row, NOW + timedelta(days=28)) is True


def test_reports_ticked_off_by_old_scan_are_found(xttv):
    xttv.pages[469090] = REPORT
    matches = known("821", 469032)
    assert run(matches)["imported_meids"] == []
    assert run(matches, tail_floor=469100)["imported_meids"] == [469090]


def test_foreign_report_is_remembered_and_not_asked_again(xttv):
    xttv.pages[101] = REPORT.replace("A-D", "A-C")
    ledger = {}
    matches = known("A", 100) + known("B", 1000)
    run(matches, ledger)
    assert ledger[101].status == led.IGNORED
    xttv.asked.clear()
    run(matches, ledger, now=NOW + timedelta(days=60))
    assert 101 not in xttv.asked and 102 in xttv.asked


def test_bot_check_stops_run_and_is_not_ok(xttv):
    xttv.pages[101] = XttvBlockedError("x")
    ledger = {}
    result = run(known("A", 100) + known("B", 1000), ledger)
    assert xttv.asked == [101]
    assert ledger == {}
    assert result["blocked"] is True and result["complete"] is False


def test_unknown_page_is_an_error_and_stays_due(xttv):
    xttv.pages[101] = "<html>Wartung</html>"
    ledger = {}
    result = run(known("A", 100) + known("B", 1000), ledger)
    assert result["errors"] == 1 and result["complete"] is False
    assert 101 not in ledger


def test_repeated_errors_abort(xttv):
    xttv.pages.update({m: TimeoutError("t") for m in range(101, 200)})
    result = run(known("A", 100) + known("B", 1000))
    assert len(xttv.asked) == led.MAX_CONSECUTIVE_ERRORS
    assert result["complete"] is False


def test_no_known_league_is_not_ok(xttv):
    result = run([])
    assert result["complete"] is False and result["problems"]


@pytest.mark.parametrize(("newest", "today", "stale"), [
    (date(2026, 11, 20), date(2026, 11, 30), False),
    (date(2026, 11, 20), date(2026, 12, 7), True),
    (date(2026, 12, 11), date(2027, 1, 4), False),   # winter break
    (date(2026, 12, 11), date(2027, 2, 8), True),
    (None, date(2026, 11, 30), True),
])
def test_staleness(newest, today, stale):
    assert bool(led.staleness_problem(newest, today)) is stale


def test_league_report_counts_only_gaps():
    ledger = {102: LedgerRow(led.IGNORED), 103: LedgerRow(led.OPEN)}
    row = led.league_report(known("A", 100, 101, 104), ledger)[0]
    assert (row["expected"], row["loaded"], row["open"]) == (4, 3, 1)
    assert row["open_meids"] == [103]


def test_challenge_page_is_detected(monkeypatch):
    class Response:
        status = 200

        class headers:
            get_content_charset = staticmethod(lambda: "utf-8")
            get_content_type = staticmethod(lambda: "text/html")

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def read(self):
            return b'<script src="https://challenges.cloudflare.com/turnstile/v0/api.js"></script>'

    monkeypatch.setattr(xttv_import.urllib.request, "urlopen", lambda *a, **k: Response())
    with pytest.raises(XttvBlockedError):
        xttv_import.fetch_match(1)


@pytest.fixture
def database(monkeypatch, tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'test.db'}")
    Base.metadata.create_all(engine)
    session = sessionmaker(bind=engine, expire_on_commit=False)
    monkeypatch.setattr(led, "SessionLocal", session)
    monkeypatch.setattr(dbi, "SessionLocal", session)
    yield session
    engine.dispose()


def test_import_writes_new_match_and_leaves_existing_untouched(xttv, database):
    old = datetime(2026, 1, 1)
    with database.begin() as session:
        session.add(XttvMatch(
            external_id="100", source_url="alt", league="A", season=SEASON,
            match_date="28.11.2026 19:30", home_team="Bleibt", parsed_at=old,
        ))
    xttv.pages[101] = REPORT
    result = LedgerImport(
        led.load_known_matches(SEASON), led.load_ledger(), season=SEASON, delay=0, now=NOW,
    ).run()
    assert result["imported_meids"] == [101]
    assert 100 not in xttv.asked
    with database() as session:
        kept = session.query(XttvMatch).filter_by(external_id="100").one()
        assert (kept.home_team, kept.source_url, kept.parsed_at) == ("Bleibt", "alt", old)
        new = session.query(XttvMatch).filter_by(external_id="101").one()
        assert len(new.players) == 8 and len(new.games) == 10
        assert session.get(XttvMeidLedger, 101).status == led.IMPORTED
        assert session.get(XttvMeidLedger, 102).status == led.OPEN


def test_dry_run_writes_nothing(xttv, database):
    xttv.pages[101] = REPORT
    assert run(known("A", 100))["imported_meids"] == [101]
    with database() as session:
        assert session.query(XttvMatch).count() == 0
        assert session.query(XttvMeidLedger).count() == 0


def test_missing_reports_are_asked_for_every_week_through_the_winter_break():
    for reason in ("not_yet", "404"):
        row = LedgerRow(led.OPEN, reason, attempts=30, last_checked_at=NOW)
        assert led.is_due(row, NOW + timedelta(days=7)) is True


class _World(led.LedgerImport):
    """Answers from a dict meid -> (league, played)."""

    world: dict = {}

    def check(self, meid, league):
        self.checked += 1
        found = self.world.get(meid)
        if found and found[1] <= self.now.date():
            self.loaded.add(meid)
            self.matches.append(led.KnownMatch(meid, *found))
            self.ledger[meid] = LedgerRow(led.IMPORTED, None, 1, self.now)
            return True
        self.ledger[meid] = LedgerRow(led.OPEN, "not_yet", 1, self.now)
        return False


def test_new_season_is_found_without_any_known_match(monkeypatch):
    start = datetime(2027, 10, 11, 4)
    world = {
        base + i: (f"Liga {base}", (start - timedelta(days=4 if i < 5 else -3)).date())
        for base in (15001, 15091, 17503) for i in range(45)
    }
    monkeypatch.setattr(_World, "world", world)
    run = _World([], {}, season="2027/2028", previous_season_end=1000, delay=0, now=start)
    result = run.run()
    assert result["leagues_total"] == 3
    assert {m.meid for m in run.matches} == {base + i for base in (15001, 15091, 17503) for i in range(5)}
    later = _World(run.matches, run.ledger, season="2027/2028", previous_season_end=1000, delay=0, now=start + timedelta(days=7))
    later.run()
    assert len(later.matches) == 3 * 45


def test_late_first_match_of_a_league_is_not_lost(monkeypatch):
    now = datetime(2026, 11, 2, 4)
    played = (now - timedelta(days=5)).date()
    monkeypatch.setattr(_World, "world", {100: ("Liga", played), 101: ("Liga", played)})
    run = _World([led.KnownMatch(101, "Liga", played)], {}, season="2026/2027", delay=0, now=now)
    run.run()
    assert 100 in run.loaded
