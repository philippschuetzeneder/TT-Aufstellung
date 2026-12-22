"""Builds the strength engine and the line-up model from the database, once per data state."""

from __future__ import annotations

import logging
import re
import threading
from collections import defaultdict
from dataclasses import dataclass
from datetime import date

from sqlalchemy import text

from .db import SessionLocal
from .lineup_model import LineupModel
from .strength_engine import StrengthEngine, replay

log = logging.getLogger(__name__)
_LOCK = threading.Lock()
_MODELS: Models | None = None
_POSITIONS = {'A': 0, 'B': 1, 'C': 2, 'D': 3, '1': 0, '2': 1, '3': 2, '4': 3}
_SCORE = re.compile(r'^\s*(\d+)\s*:\s*(\d+)\s*$')


@dataclass
class Models:
    engine: StrengthEngine
    lineups: LineupModel
    names: dict[str, str]
    last_match: date | None


def day_number(value: date) -> int:
    """Days counted from a Monday, as the engine expects."""
    return value.toordinal() - 1


def _match_date(value: str | None) -> date | None:
    match = re.match(r'(\d{2})\.(\d{2})\.(\d{4})', value or '')
    try:
        return date(int(match[3]), int(match[2]), int(match[1])) if match else None
    except ValueError:
        return None


def _plain(value: str) -> str:
    return re.sub(r'[^a-z]', '', (value or '').lower().translate(str.maketrans('äöüß', 'aous')))


def _pair_from_label(label: str, side: list[tuple[str, str]]):
    """Doubles are stored as "Name Vorname Name Vorname"."""
    plain = _plain(label)
    found = [pid for pid, name in side if _plain(name) and _plain(name) in plain]
    return tuple(found) if len(found) == 2 else None


def build_models(session) -> Models:
    matches = {}
    for row in session.execute(text(
        'SELECT id, match_date, league, home_team, away_team FROM xttv_matches'
    )):
        played = _match_date(row.match_date)
        if played:
            matches[row.id] = (day_number(played), played, (row.league or '')[-9:], row.home_team, row.away_team)
    sides = defaultdict(list)
    names = {}
    for row in session.execute(text(
        'SELECT match_id, side, external_player_id AS pid, position, name FROM match_players'
        ' WHERE external_player_id IS NOT NULL ORDER BY id'
    )):
        pid = str(row.pid)
        names[pid] = row.name
        sides[(row.match_id, row.side)].append((pid, row.position, row.name))
    singles, doubles, doubles_of = [], [], defaultdict(dict)
    for row in session.execute(text(
        'SELECT match_id, sequence, game_type, home_position, away_position, home_player, away_player, result'
        ' FROM match_games ORDER BY match_id, sequence'
    )):
        score = _SCORE.match(row.result or '')
        if not score or row.match_id not in matches:
            continue
        day, home, away = matches[row.match_id][0], sides[(row.match_id, 'home')], sides[(row.match_id, 'away')]
        hs, as_ = int(score[1]), int(score[2])
        if row.game_type == 'singles':
            h = next((p for p, pos, _ in home if pos == row.home_position), None)
            a = next((p for p, pos, _ in away if pos == row.away_position), None)
            if h and a:
                singles.append((row.match_id, day, h, a, hs, as_))
        elif row.game_type == 'doubles':
            pair_h = _pair_from_label(row.home_player, [(p, n) for p, _, n in home])
            pair_a = _pair_from_label(row.away_player, [(p, n) for p, _, n in away])
            if pair_h and pair_a:
                doubles.append((day, *pair_h, *pair_a, hs, as_))
                doubles_of[row.match_id][row.sequence] = (pair_h, pair_a)

    engine = StrengthEngine()
    engine.load_ratings(
        (row.pid, day_number(row.observed_at.date()), row.rc_rating, row.rc_deviation)
        for row in session.execute(text(
            'SELECT p.external_player_id AS pid, s.observed_at, s.rc_rating, s.rc_deviation'
            ' FROM player_rating_snapshots s JOIN xttv_players p ON p.id = s.player_id'
            " WHERE s.source = 'ratingscentral' AND s.rc_rating IS NOT NULL"
        ))
    )
    singles.sort(key=lambda r: (r[1], r[0]))
    doubles.sort(key=lambda r: r[0])
    replay(engine, singles, doubles, day_number(date.today()) + 1)

    lineups = LineupModel()
    for match_id, (day, _, season, *teams) in sorted(matches.items(), key=lambda kv: (kv[1][0], kv[0])):
        pairs = doubles_of.get(match_id, {})
        for index, side in enumerate(('home', 'away')):
            slots = {}
            for pid, position, _ in sides[(match_id, side)]:
                slot = _POSITIONS.get((position or '').strip().upper())
                if slot is not None:
                    slots.setdefault(slot, pid)
            if teams[index] and len(slots) >= 3 and len(set(slots.values())) == len(slots):
                both = (pairs[5][index], pairs[10][index]) if 5 in pairs and 10 in pairs else None
                lineups.add_side(teams[index], day, season, tuple(slots.get(i) for i in range(4)), both)
    return Models(engine, lineups, names, max((m[1] for m in matches.values()), default=None))


def get_models(wait_seconds: float = -1) -> Models | None:
    """None when another thread is still building after ``wait_seconds`` (-1 = wait for it)."""
    global _MODELS
    today = day_number(date.today()) + 1
    if not _LOCK.acquire(timeout=wait_seconds):
        return None
    try:
        if _MODELS is None:
            with SessionLocal() as session:
                _MODELS = build_models(session)
            wrong = [p for p in _MODELS.engine.players if _MODELS.engine.rating_mismatch(p)]
            if wrong:
                log.warning('RC contradicts the results, probably another player: %s',
                            ', '.join(f'{_MODELS.names.get(p, p)} ({p})' for p in wrong))
        _MODELS.engine.set_day(today)
        return _MODELS
    finally:
        _LOCK.release()


def clear_models() -> None:
    global _MODELS
    with _LOCK:
        _MODELS = None


def warm_up() -> None:
    """Build ahead of the first request; the first user should not wait."""
    try:
        get_models()
    except Exception:  # noqa: BLE001 - the app must start without a database
        log.exception('Strength engine could not be built')
