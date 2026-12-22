"""Find and import missing XTTV reports from the MEIDs we already know.

XTTV numbers a league's fixtures as one contiguous block for the whole season, in
round order. The imported matches therefore tell us where every league lives and which
MEIDs are due next, without needing the (bot-protected) schedule pages.

Every MEID without a report stays *open* in ``xttv_meid_ledger`` and is asked for again,
so postponed matches and late entries are picked up. Nothing is ever skipped for good
merely because the report was missing once.

A new season starts without any known MEID. In autumn the run therefore also samples the
range after the previous season: rounds are numbered consecutively, so every fourth MEID is
enough to hit each league that has played.

If XTTV answers with its bot check, the run stops and reports it. It is not worked around.
"""

from __future__ import annotations

import sys
import time
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta

from . import xttv_db_import as dbi
from .db import SessionLocal, create_all
from .models import XttvMatch, XttvMeidLedger
from .xttv_import import XttvBlockedError, fetch_match
from .xttv_parser import parse_match

REQUEST_DELAY = 0.3
# Consecutive missing reports after which a league (two full rounds) / the open end is done.
LEAGUE_MISS_STREAK = 10
TAIL_MISS_STREAK = 25
# MEIDs before the first known match of a league: its very first match may be late.
LEAD_IN = 5
# Search for leagues of a new season.
DISCOVERY_STRIDE = 4
DISCOVERY_MAX_RANGE = 40000   # seasons were 13,000 to 16,000 MEIDs apart so far
DISCOVERY_TAIL = 3500         # largest gap inside a season so far: 2,400
# "No report yet" is asked for every week, however often: before a winter break the next
# rounds are asked for many times in vain. Only pages we cannot use (other game systems,
# broken reports) slow down to monthly.
NOT_YET_REASONS = frozenset({"not_yet", "404"})
FREQUENT_ATTEMPTS = 6
SLOW_RECHECK = timedelta(days=27)
# Give up on the run when XTTV keeps failing instead of hammering it.
MAX_CONSECUTIVE_ERRORS = 5
STALE_AFTER_DAYS = 16

OPEN = "open"
IGNORED = "ignored"
IMPORTED = "imported"


@dataclass
class KnownMatch:
    meid: int
    league: str
    played: date | None


@dataclass
class LedgerRow:
    status: str
    reason: str | None = None
    attempts: int = 0
    last_checked_at: datetime | None = None


@dataclass
class Block:
    """MEID range of one league; ``end`` is None for the open end after the last league."""

    league: str
    start: int
    end: int | None
    known: list[KnownMatch] = field(default_factory=list)

    @property
    def last_known(self) -> int:
        return max(m.meid for m in self.known)


def current_season(today: date | None = None) -> str:
    return max(dbi.get_target_seasons(today=today))


def parse_match_date(value: str | None) -> date | None:
    try:
        return datetime.strptime((value or "")[:10], "%d.%m.%Y").date()
    except ValueError:
        return None


def build_blocks(matches: list[KnownMatch]) -> list[Block]:
    by_league: dict[str, list[KnownMatch]] = defaultdict(list)
    for match in matches:
        by_league[match.league].append(match)
    groups = sorted(by_league.items(), key=lambda item: min(m.meid for m in item[1]))
    starts = [min(m.meid for m in known) for _, known in groups]
    return [
        Block(
            league=league,
            start=starts[i],
            end=starts[i + 1] - 1 if i + 1 < len(starts) else None,
            known=sorted(known, key=lambda m: m.meid),
        )
        for i, (league, known) in enumerate(groups)
    ]


def is_due(row: LedgerRow | None, now: datetime) -> bool:
    if row is None or row.last_checked_at is None:
        return True
    if row.status != OPEN:
        return False
    if row.reason in NOT_YET_REASONS or row.attempts < FREQUENT_ATTEMPTS:
        return True
    return now - row.last_checked_at >= SLOW_RECHECK


def staleness_problem(newest: date | None, today: date) -> str | None:
    """Matches are played weekly mid-October..mid-December and February..March."""
    md = (today.month, today.day)
    in_season = (10, 12) <= md <= (12, 14) or (2, 2) <= md <= (3, 31)
    if not in_season:
        return None
    if newest is None:
        return "Keine Spiele der laufenden Saison in der Datenbank."
    age = (today - newest).days
    if age > STALE_AFTER_DAYS:
        return f"Neuestes Spiel ist {age} Tage alt ({newest:%d.%m.%Y}), obwohl die Saison läuft."
    return None


def league_report(matches: list[KnownMatch], ledger: dict[int, LedgerRow]) -> list[dict]:
    """Expected / loaded / open per league, up to the newest loaded match."""
    out = []
    for block in build_blocks(matches):
        loaded = {m.meid for m in block.known}
        last = block.last_known if block.end is None else min(block.last_known, block.end)
        ids = range(block.start, last + 1)
        open_ids = [
            i for i in ids
            if i not in loaded and (i not in ledger or ledger[i].status == OPEN)
        ]
        dates = [m.played for m in block.known if m.played]
        out.append({
            "league": block.league,
            "expected": len(loaded) + len(open_ids),
            "loaded": len(loaded),
            "open": len(open_ids),
            "open_meids": open_ids,
            "newest": max(dates).isoformat() if dates else None,
        })
    return out


def load_known_matches(season: str) -> list[KnownMatch]:
    with SessionLocal() as session:
        rows = (
            session.query(XttvMatch.external_id, XttvMatch.league, XttvMatch.match_date)
            .filter(XttvMatch.season == season)
            .all()
        )
    return [
        KnownMatch(int(ext), league or "?", parse_match_date(played))
        for ext, league, played in rows
        if str(ext).isdigit()
    ]


def last_meid_before(season: str) -> int | None:
    """Highest MEID of all earlier seasons."""
    with SessionLocal() as session:
        ids = session.query(XttvMatch.external_id).filter(XttvMatch.season < season).all()
    return max((int(ext) for (ext,) in ids if str(ext).isdigit()), default=None)


def load_ledger() -> dict[int, LedgerRow]:
    with SessionLocal() as session:
        rows = session.query(XttvMeidLedger).all()
        return {
            r.meid: LedgerRow(r.status, r.reason, r.attempts, r.last_checked_at) for r in rows
        }


def _save_ledger_row(meid: int, season: str, league: str | None, row: LedgerRow) -> None:
    with SessionLocal.begin() as session:
        entry = session.get(XttvMeidLedger, meid)
        if entry is None:
            entry = XttvMeidLedger(meid=meid, season=season, first_checked_at=row.last_checked_at)
            session.add(entry)
        entry.league = league
        entry.status = row.status
        entry.reason = row.reason
        entry.attempts = row.attempts
        entry.last_checked_at = row.last_checked_at


class _Abort(Exception):
    pass


class LedgerImport:
    """One run. With ``dry_run`` nothing is written; found matches are only listed."""

    def __init__(
        self,
        matches: list[KnownMatch],
        ledger: dict[int, LedgerRow],
        *,
        season: str,
        dry_run: bool = False,
        tail_floor: int | None = None,
        previous_season_end: int | None = None,
        delay: float = REQUEST_DELAY,
        now: datetime | None = None,
    ) -> None:
        self.matches = list(matches)
        self.loaded = {m.meid for m in matches}
        self.ledger = ledger
        self.season = season
        self.dry_run = dry_run
        self.tail_floor = tail_floor or 0
        self.previous_season_end = previous_season_end
        self.delay = delay
        self.now = now or datetime.utcnow()
        self.found: list[dict] = []
        self.failures: list[dict] = []
        self.checked = 0
        self.blocked = False
        self._error_streak = 0

    # -- single MEID -----------------------------------------------------------------

    def _record(self, meid: int, league: str | None, status: str, reason: str | None = None) -> None:
        old = self.ledger.get(meid)
        row = LedgerRow(status, reason, (old.attempts if old else 0) + 1, self.now)
        self.ledger[meid] = row
        if not self.dry_run:
            _save_ledger_row(meid, self.season, league, row)

    def _fail(self, meid: int, reason: str) -> None:
        """Errors never touch the ledger, so the MEID is due again next time."""
        self.failures.append({"meid": meid, "error": reason})

    def check(self, meid: int, league: str | None) -> bool:
        """Ask XTTV for one report. Returns True when a report exists."""
        self.checked += 1
        if self.delay:
            time.sleep(self.delay)
        try:
            html, status, content_type, url = fetch_match(meid)
        except XttvBlockedError:
            self.blocked = True
            raise _Abort from None
        except Exception as exc:
            if getattr(exc, "code", None) == 404:
                self._error_streak = 0
                self._record(meid, league, OPEN, "404")
                return False
            self._fail(meid, f"{type(exc).__name__}: {exc}")
            self._error_streak += 1
            if self._error_streak >= MAX_CONSECUTIVE_ERRORS:
                raise _Abort from None
            return False
        self._error_streak = 0

        cls = dbi._classify_html(meid, html)
        kind = cls["status"]
        if kind == "miss":
            self._record(meid, league, OPEN, cls.get("reason"))
            return False
        if kind == "unrecognized":
            self._fail(meid, "Unbekannter Seiteninhalt von XTTV")
            return False
        if kind == "valid_outside_filter":
            self._record(meid, league, IGNORED, cls.get("filter_reason"))
            return True
        if kind != "importable":
            # Possibly still being entered on XTTV: stays open and is asked for again.
            self._record(meid, league, OPEN, cls.get("invalid_reason") or cls.get("parse_error"))
            return True

        parsed = parse_match(html, meid)
        try:
            if not self.dry_run and not dbi._is_imported(meid):
                dbi._persist_import(meid, html, status, content_type, url, parsed)
        except Exception as exc:
            self._fail(meid, f"{type(exc).__name__}: {exc}")
            return True
        self.loaded.add(meid)
        self.matches.append(
            KnownMatch(meid, parsed.get("league") or "?", parse_match_date(parsed.get("match_date")))
        )
        self.found.append({
            key: parsed.get(key)
            for key in ("league", "match_date", "home_team", "away_team", "team_result")
        } | {"meid": meid})
        self._record(meid, parsed.get("league"), IMPORTED)
        return True

    # -- ranges ----------------------------------------------------------------------

    def _exists(self, meid: int, league: str | None) -> bool:
        if meid in self.loaded:
            return True
        row = self.ledger.get(meid)
        if is_due(row, self.now):
            return self.check(meid, league)
        return row.status != OPEN

    def walk_block(self, block: Block) -> None:
        if block.end is None:
            streak_stop, floor, league = TAIL_MISS_STREAK, self.tail_floor, None
        else:
            streak_stop, floor, league = LEAGUE_MISS_STREAK, 0, block.league
        # Holes left by postponed matches never end the walk.
        floor = max(floor, block.last_known)
        streak = 0
        meid = block.start
        while block.end is None or meid <= block.end:
            streak = 0 if self._exists(meid, league) else streak + 1
            if meid > floor and streak >= streak_stop:
                return
            meid += 1

    def discover(self) -> None:
        """Find leagues without a known match; the block walk then loads the rest of them."""
        if not self.previous_season_end:
            return
        known = [m.meid for m in self.matches]
        newest = max(known, default=None)
        if not known:
            meid = self.previous_season_end + 1
        else:  # in winter only new groups at the end are possible
            meid = min(known) if self.now.month >= 10 else newest + 1
        while meid <= (self.previous_season_end + DISCOVERY_MAX_RANGE if newest is None else newest + DISCOVERY_TAIL):
            before = len(self.matches)
            self._exists(meid, None)
            if len(self.matches) > before:
                newest = max(newest or 0, meid)
            meid += DISCOVERY_STRIDE

    def _new_leagues_possible(self) -> bool:
        """October and November; second-half groups are created in January and February."""
        return not self.matches or self.now.month in {1, 2, 10, 11}

    def run(self) -> dict:
        blocks: list[Block] = []
        done = 0
        try:
            if self._new_leagues_possible():
                self.discover()
            blocks = build_blocks(self.matches)
            for block in blocks:
                before = len(self.found)
                self.walk_block(block)
                for meid in range(block.start - 1, block.start - 1 - LEAD_IN, -1):
                    self._exists(meid, None)
                done += 1
                print(
                    f"[xttv] {done}/{len(blocks)} {block.league[:50]}: "
                    f"+{len(self.found) - before}, {self.checked} Abfragen",
                    file=sys.stderr, flush=True,
                )
        except _Abort:
            blocks = blocks or build_blocks(self.matches)
        return self.result(leagues_checked=done, leagues_total=len(blocks))

    def result(self, *, leagues_checked: int, leagues_total: int) -> dict:
        today = self.now.date()
        dates = [m.played for m in self.matches if m.played and m.played <= today]
        newest = max(dates) if dates else None
        problems: list[str] = []
        if self.blocked:
            problems.append("XTTV verlangt eine Bot-Prüfung, der Import wurde abgebrochen.")
        if not leagues_total:
            problems.append(f"Keine Liga der Saison {self.season} bekannt, Startbereich fehlt.")
        if self.failures:
            problems.append(f"{len(self.failures)} Spielberichte konnten nicht geladen werden.")
        if leagues_checked < leagues_total and not self.blocked:
            problems.append("Lauf nach mehreren Fehlern hintereinander abgebrochen.")
        stale = staleness_problem(newest, today)
        if stale:
            problems.append(stale)
        leagues = league_report(self.matches, self.ledger)
        return {
            "complete": not problems,
            "problems": problems,
            "blocked": self.blocked,
            "season": self.season,
            "dry_run": self.dry_run,
            "checked": self.checked,
            "imported": len(self.found),
            "imported_meids": [m["meid"] for m in self.found],
            "found": self.found,
            "errors": len(self.failures),
            "failures": self.failures[:50],
            "leagues_checked": leagues_checked,
            "leagues_total": leagues_total,
            "open_gaps": sum(row["open"] for row in leagues),
            "newest_match": newest.isoformat() if newest else None,
            "leagues": leagues,
        }


def import_missing_reports(*, dry_run: bool = False) -> dict:
    """Import every report XTTV has and we do not, for the current season."""
    if not dry_run:
        create_all()
    season = current_season()
    return LedgerImport(
        load_known_matches(season),
        {} if dry_run else load_ledger(),
        season=season,
        dry_run=dry_run,
        # The old forward scan ticked MEIDs up to here off for good; look at them again.
        tail_floor=dbi._read_scan_frontier(),
        previous_season_end=last_meid_before(season),
    ).run()


def database_status() -> dict:
    """Completeness from the database alone (no requests to XTTV)."""
    matches = load_known_matches(current_season())
    today = date.today()
    dates = [m.played for m in matches if m.played and m.played <= today]
    newest = max(dates) if dates else None
    return {
        "loaded": len(matches),
        "newest_match": newest.isoformat() if newest else None,
        "open_gaps": sum(row["open"] for row in league_report(matches, load_ledger())),
        "problem": staleness_problem(newest, today),
    }
