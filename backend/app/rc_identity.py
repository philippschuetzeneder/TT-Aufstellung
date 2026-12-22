"""Is this Ratings Central profile really this XTTV player?

Many players share a name. Ratings Central stores one event per league week, so the
right profile has events in exactly the weeks the player played on XTTV. A namesake
does not. This decides new links, and finds and repairs wrong ones.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import date, datetime, timedelta

from sqlalchemy import text

from .db import SessionLocal
from .models import PlayerRatingSnapshot, XttvPlayer
from .rc_import import fetch_player_history, import_rc_player, parse_player_history

log = logging.getLogger(__name__)
HISTORY_DAYS = 3 * 365          # parse_player_history keeps three years
RECENT_DAYS = 8                 # the newest week may not be rated yet
SUSPICIOUS_COVERAGE = 0.7
MIN_SIMILARITY = 0.5
MIN_LEAD = 0.25


@dataclass(frozen=True)
class Fit:
    rc_player_id: int
    hits: int       # weeks played and rated
    played: int     # weeks played
    extra: int      # weeks rated without a match (tournaments, or somebody else)
    rating: float | None = None

    @property
    def similarity(self) -> float:
        total = self.played + self.extra
        return self.hits / total if total else 0.0


def week_of(value: date) -> int:
    return (value.toordinal() - 1) // 7


def _window(today: date) -> tuple[date, date]:
    return today - timedelta(days=HISTORY_DAYS), today - timedelta(days=RECENT_DAYS)


def played_weeks(session, external_id: str, today: date | None = None) -> set[int]:
    first, last = _window(today or date.today())
    weeks = set()
    for value in session.execute(text(
        'SELECT DISTINCT m.match_date FROM match_players mp JOIN xttv_matches m ON m.id = mp.match_id'
        ' WHERE mp.external_player_id = :pid'
    ), {'pid': str(external_id)}).scalars():
        try:
            day = datetime.strptime((value or '')[:10], '%d.%m.%Y').date()
        except ValueError:
            continue
        if first <= day <= last:
            weeks.add(week_of(day))
    return weeks


def compare(rc_player_id: int, played: set[int], events: set[int], rating: float | None = None) -> Fit:
    return Fit(int(rc_player_id), len(played & events), len(played), len(events - played), rating)


def fetch_fit(rc_player_id: int, played: set[int], today: date | None = None) -> Fit:
    parsed = parse_player_history(fetch_player_history(int(rc_player_id))[0])
    first, last = _window(today or date.today())
    days = (date.fromisoformat(e['observed_at']) for e in parsed['history'])
    return compare(
        rc_player_id, played, {week_of(d) for d in days if first <= d <= last}, parsed['current']['rc_rating'],
    )


def pick(fits: list[Fit]) -> Fit | None:
    """The one profile that clearly fits, else None. Never a guess."""
    ranked = sorted(fits, key=lambda f: (-f.similarity, -f.hits, f.rc_player_id))
    if not ranked or not ranked[0].hits or ranked[0].similarity < MIN_SIMILARITY:
        return None
    if len(ranked) > 1 and ranked[0].similarity - ranked[1].similarity < MIN_LEAD:
        return None
    return ranked[0]


def identify(external_id: str, candidate_ids: list[int]) -> tuple[Fit | None, list[Fit]]:
    """Compare all namesakes. Without a played week in the window nothing can be decided."""
    with SessionLocal() as session:
        played = played_weeks(session, external_id)
    if not played:
        return None, []
    fits = [fetch_fit(i, played) for i in dict.fromkeys(int(c) for c in candidate_ids)]
    return pick(fits), fits


def suspicious_players(today: date | None = None) -> list[str]:
    """Linked players whose stored rating events miss their match weeks (no requests)."""
    first, last = _window(today or date.today())
    with SessionLocal() as session:
        rows = session.execute(text("""
            WITH played AS (
                SELECT DISTINCT p.id, p.external_player_id AS pid,
                       date_trunc('week', to_date(left(m.match_date, 10), 'DD.MM.YYYY'))::date AS week
                FROM xttv_players p
                JOIN match_players mp ON mp.external_player_id = p.external_player_id
                JOIN xttv_matches m ON m.id = mp.match_id
                WHERE p.rc_player_id IS NOT NULL AND m.match_date ~ '^\\d{2}\\.\\d{2}\\.\\d{4}'
                  AND to_date(left(m.match_date, 10), 'DD.MM.YYYY') BETWEEN :first AND :last
            )
            SELECT pl.pid FROM played pl
            GROUP BY pl.id, pl.pid
            HAVING count(*) FILTER (WHERE EXISTS (
                SELECT 1 FROM player_rating_snapshots s
                WHERE s.player_id = pl.id AND s.source = 'ratingscentral'
                  AND s.observed_at::date <> s.imported_at::date
                  AND date_trunc('week', s.observed_at)::date = pl.week
            )) < :coverage * count(*)
        """), {'first': first, 'last': last, 'coverage': SUSPICIOUS_COVERAGE}).scalars().all()
    return sorted(str(r) for r in rows)


def proposals(external_ids: list[str]) -> list[dict]:
    """For doubtful links: the profile that fits instead. Reads only."""
    from .rc_manual_overrides import RC_PLAYER_OVERRIDES
    from .rc_matching import score_name, search_fresh

    out = []
    for external_id in external_ids:
        with SessionLocal() as session:
            player = session.query(XttvPlayer).filter_by(external_player_id=str(external_id)).one_or_none()
            if player is None or str(external_id) in RC_PLAYER_OVERRIDES:
                continue
            name, club, current = player.name, player.club, player.rc_player_id
        entry = {'xttv_player_id': str(external_id), 'name': name, 'club': club, 'current': current, 'proposed': None}
        try:
            ids = [c['rc_player_id'] for c in search_fresh(name) if score_name(name, c.get('name', '')) >= 95]
            best, fits = identify(external_id, ([current] if current else []) + ids)
        except Exception as exc:  # noqa: BLE001 - one unreachable profile must not stop the check
            entry['error'] = f'{type(exc).__name__}: {exc}'
            out.append(entry)
            continue
        entry['fits'] = [
            {'rc_player_id': f.rc_player_id, 'hits': f.hits, 'played': f.played, 'extra': f.extra, 'rating': f.rating}
            for f in sorted(fits, key=lambda f: -f.similarity)
        ]
        if best and best.rc_player_id != current:
            entry['proposed'] = best.rc_player_id
        entry['confirmed'] = bool(best and best.rc_player_id == current)
        out.append(entry)
    return out


def relink(changes: dict[str, int]) -> dict:
    """Move players to other profiles and load that history. Swaps are possible."""
    changes = {str(k): int(v) for k, v in changes.items()}
    with SessionLocal.begin() as session:
        for external_id, rc_id in changes.items():
            holder = session.query(XttvPlayer).filter_by(rc_player_id=rc_id).one_or_none()
            if holder is not None and holder.external_player_id not in changes:
                raise ValueError(f'RC {rc_id} gehört bereits zu {holder.name} ({holder.external_player_id})')
        players = session.query(XttvPlayer).filter(XttvPlayer.external_player_id.in_(changes)).all()
        if len(players) != len(changes):
            raise ValueError('unknown XTTV player in changes')
        for player in players:
            player.rc_player_id = None
        session.flush()
        for player in players:
            session.query(PlayerRatingSnapshot).filter_by(player_id=player.id, source='ratingscentral').delete()
            player.rc_player_id = changes[player.external_player_id]
    done, failed = [], {}
    for external_id, rc_id in changes.items():
        try:
            with SessionLocal() as session:
                player = session.query(XttvPlayer).filter_by(external_player_id=external_id).one()
                name, club = player.name, player.club
            import_rc_player(rc_id, xttv_external_player_id=external_id, xttv_name=name, xttv_club=club)
            done.append(external_id)
        except Exception as exc:  # noqa: BLE001 - the weekly run loads a missing history again
            failed[external_id] = f'{type(exc).__name__}: {exc}'
    return {'ok': not failed, 'relinked': done, 'failed': failed}


def weekly_check(*, auto_relink: bool = False) -> dict:
    """Look for wrong links after an update; with ``auto_relink`` clear cases are repaired."""
    from .engine_service import build_models

    doubtful = set(suspicious_players())
    with SessionLocal() as session:
        engine = build_models(session).engine
        doubtful |= {p for p in engine.players if engine.rating_mismatch(p)}
    checked = proposals(sorted(doubtful))
    changes = [e for e in checked if e['proposed']]
    result = {
        'doubtful': len(checked),
        'proposals': [{k: e[k] for k in ('xttv_player_id', 'name', 'club', 'current', 'proposed')} for e in changes],
        'relinked': [],
        'histories_completed': 0,
    }
    # Right profile, but events are missing in our copy: load the whole history once more.
    for entry in checked:
        if entry.get('confirmed'):
            try:
                import_rc_player(
                    entry['current'], xttv_external_player_id=entry['xttv_player_id'],
                    xttv_name=entry['name'], xttv_club=entry['club'],
                )
                result['histories_completed'] += 1
            except Exception:  # noqa: BLE001 - tried again next week
                log.exception('RC history %s', entry['current'])
    if auto_relink and changes:
        outcome = relink({e['xttv_player_id']: e['proposed'] for e in changes})
        result['relinked'], result['failed'] = outcome['relinked'], outcome['failed']
    return result
