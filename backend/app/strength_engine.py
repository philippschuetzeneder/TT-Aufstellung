"""Player strengths and win probabilities, learned from every imported game.

The engine replays all matches week by week. A week is predicted only with what
was known on its Monday, so the same code serves the app and the backtests.

Strength (in logits) = RC rating
    - deduction for an uncertain RC (large deviation)
    + experience (few games on record: weaker than the RC says)
    + trend: clear risers are better than their RC, which lags behind
    + form: results in sets compared with what was expected.
A singles game adds the head-to-head record, the general home advantage and
the personal home/away strength of both players.
All constants are fitted on seasons 2023/24-2024/25 and checked on later ones.
"""

from __future__ import annotations

import math
from bisect import bisect_left
from collections import defaultdict

EPOCH_WEEKDAY = 0  # day numbers count from a Monday

RC_SLOPE = 0.96 / 100.0
RC_UNCERTAINTY = 1e-4
DEVIATION_FREE = 55.0
DEVIATION_PENALTY = 0.80
MISSING_DEVIATION = 120.0
EXPERIENCE_WEIGHT = 0.25
EXPERIENCE_FULL = 20
HOME_ADVANTAGE = 0.165
GAMES_WINDOW_DAYS = 730

FORM_SCALE = 0.42        # slope of the expected set score against the win logit
FORM_HALF_LIFE = 200.0   # days
FORM_PRIOR = 1.5
FORM_GAIN = 0.60
# Share of an RC change since those games that already contains the same performance.
FORM_ABSORBED = 0.70
# Set score of the winner: a clear 3:0 says far more about strength than 3:1 or 3:2.
SET_SCORE = {3: 1.0, 2: 0.60, 1: 0.50}

# RC change over two years (or since the first rating). RC reacts slowly, so clear risers are
# better than their rating; after a clear drop part of the old level comes back.
TREND_DAYS = 728
TREND_MIN_DAYS = 120
TREND_KNOT = 100.0
TREND_CAP = 400.0
TREND_RISE = 0.15  # logits per 100 RC points above the knot
TREND_DROP = 0.12  # logits per 100 RC points lost

# Personal home/away strength: results at home against results away, beyond expectation.
VENUE_WEIGHT = 0.60
VENUE_PRIOR = 40.0

H2H_WEIGHT = 1.7
H2H_PRIOR = 4.6

DOUBLES_SLOPE = 0.95
DOUBLES_UNCERTAINTY = 3e-5
DOUBLES_HOME = 0.175
DOUBLES_FORM_WEIGHT = 2.3
DOUBLES_FORM_PRIOR = 8.0
DOUBLES_FORM_HALF_LIFE = 900.0
DOUBLES_FORM_SCALE = 0.70
DOUBLES_SET_SCORE = {3: 1.0, 2: 0.75, 1: 0.60}

# RC values contradicting the results this strongly belong to somebody else (same name).
MISMATCH_MIN_GAMES = 10
MISMATCH_Z = 8.0


def sigmoid(z: float) -> float:
    if z < -35.0:
        return 1e-15
    if z > 35.0:
        return 1.0 - 1e-15
    return 1.0 / (1.0 + math.exp(-z))


def logit(p: float) -> float:
    p = min(max(p, 1e-9), 1.0 - 1e-9)
    return math.log(p / (1.0 - p))


def _set_score(own: int, opp: int, table: dict[int, float]) -> float:
    diff = own - opp
    value = table.get(min(3, max(1, abs(diff))), 1.0) if diff else 0.5
    return value if diff > 0 else 1.0 - value


class _Player:
    __slots__ = (
        'rc_days', 'rc_values', 'rc_devs', 'days', 'form_sum', 'form_weight', 'form_day', 'form_rc', 'form_rc_weight',
        'dbl_sum', 'dbl_weight', 'dbl_day', 'z_sum', 'z_var', 'z_games', 'level_sum', 'level_n', 'venue',
    )

    def __init__(self):
        self.rc_days: list[int] = []
        self.rc_values: list[float] = []
        self.rc_devs: list[float | None] = []
        self.days: list[int] = []
        self.form_sum = self.form_weight = self.dbl_sum = self.dbl_weight = 0.0
        self.form_day = self.dbl_day = 0
        self.form_rc = self.form_rc_weight = 0.0  # RC at the time of those games
        self.z_sum = self.z_var = 0.0
        self.z_games = 0
        self.level_sum = 0.0
        self.level_n = 0
        self.venue = [0.0, 0.0, 0.0, 0.0]  # residual and information at home, away


class StrengthEngine:
    """Feed ratings once, then games in weekly batches; query in between."""

    def __init__(self):
        self.players: dict[str, _Player] = defaultdict(_Player)
        self.h2h: dict[tuple[str, str], list[float]] = {}
        self.today = 0
        self._cache: dict = {}

    # ---- input -------------------------------------------------------------
    def load_ratings(self, rows) -> None:
        """rows: (player_id, day, rating, deviation), any order."""
        by_player = defaultdict(dict)
        for pid, day, rating, deviation in rows:
            by_player[str(pid)][int(day)] = (float(rating), deviation)
        for pid, series in by_player.items():
            player = self.players[pid]
            player.rc_days = sorted(series)
            player.rc_values = [series[d][0] for d in player.rc_days]
            player.rc_devs = [series[d][1] for d in player.rc_days]

    def set_day(self, day: int) -> None:
        """Everything strictly before ``day`` is known."""
        if day != self.today:
            self.today = day
            self._cache = {}

    def add_week(self, singles, doubles) -> None:
        """singles: (match, day, home, away, home_sets, away_sets);
        doubles: (day, h1, h2, a1, a2, home_sets, away_sets). Predict first, then learn."""
        updates = []
        levels = defaultdict(list)
        for match, _, home, away, _, _ in singles:
            levels[match].extend((home, away))
        fallback = {match: self.average_rating(ids) for match, ids in levels.items()}
        for match, day, home, away, hs, as_ in singles:
            level = fallback[match]
            h, a = self.features(home, level), self.features(away, level)
            base = self._singles_logit(h, a) + HOME_ADVANTAGE
            expected = sigmoid(FORM_SCALE * (base + self._form(home) - self._form(away)))
            slope = FORM_SCALE * expected * (1.0 - expected)
            residual = _set_score(hs, as_, SET_SCORE) - expected
            # Head-to-head: result against the expectation without the record itself.
            p_form = sigmoid(base + self._venue(home, True) - self._venue(away, False) + self._form(home) - self._form(away))
            p_rc = sigmoid(RC_SLOPE * 0.93 * (h['raw_rc'] - a['raw_rc']) + HOME_ADVANTAGE) if (
                h['raw_rc'] is not None and a['raw_rc'] is not None) else None
            updates.append((day, home, away, residual, slope, float(hs > as_) - p_form, p_rc, float(hs > as_), level, p_form * (1.0 - p_form)))
        dbl_updates = []
        for day, h1, h2, a1, a2, hs, as_ in doubles:
            level = self.average_rating((h1, h2, a1, a2))
            z = self._doubles_logit((h1, h2), (a1, a2), level, form=False) + DOUBLES_HOME
            dbl_updates.append((day, (h1, h2), (a1, a2), _set_score(hs, as_, DOUBLES_SET_SCORE) - sigmoid(DOUBLES_FORM_SCALE * z)))

        for day, home, away, residual, slope, h2h_res, p_rc, won, level, _ in updates:
            for pid, sign in ((home, 1.0), (away, -1.0)):
                player = self.players[pid]
                offset = self._form(pid)
                self._decay_form(player)
                updates_offset = offset / FORM_GAIN
                player.form_sum += sign * residual + slope * updates_offset
                player.form_weight += slope
                rating = self.rating(pid)[0]
                if rating is not None:
                    player.form_rc += slope * rating
                    player.form_rc_weight += slope
        # second pass: bookkeeping that must not influence this week's offsets
        for day, home, away, residual, slope, h2h_res, p_rc, won, level, info in updates:
            for pid, sign in ((home, 1.0), (away, -1.0)):
                player = self.players[pid]
                player.days.append(day)
                player.level_sum += level
                player.level_n += 1
                if p_rc is not None:
                    player.z_sum += sign * (won - p_rc)
                    player.z_var += p_rc * (1.0 - p_rc)
                    player.z_games += 1
            key, sign = ((home, away), 1.0) if home < away else ((away, home), -1.0)
            self.players[home].venue[0] += h2h_res
            self.players[home].venue[1] += info
            self.players[away].venue[2] -= h2h_res
            self.players[away].venue[3] += info
            record = self.h2h.setdefault(key, [0.0, 0])
            record[0] += sign * h2h_res
            record[1] += 1
        for day, pair_h, pair_a, residual in dbl_updates:
            for pids, sign in ((pair_h, 1.0), (pair_a, -1.0)):
                for pid in pids:
                    player = self.players[pid]
                    factor = 0.5 ** ((self.today - player.dbl_day) / DOUBLES_FORM_HALF_LIFE)
                    player.dbl_sum = player.dbl_sum * factor + sign * residual
                    player.dbl_weight = player.dbl_weight * factor + 1.0
                    player.dbl_day = self.today
        self._cache = {}

    # ---- player level ------------------------------------------------------
    def _decay_form(self, player: _Player) -> None:
        if player.form_day != self.today:
            factor = 0.5 ** ((self.today - player.form_day) / FORM_HALF_LIFE)
            player.form_sum *= factor
            player.form_weight *= factor
            player.form_rc *= factor
            player.form_rc_weight *= factor
            player.form_day = self.today

    def _form(self, pid: str) -> float:
        key = ('form', pid)
        value = self._cache.get(key)
        if value is None:
            player = self.players.get(pid)
            if player is None:
                value = 0.0
            else:
                factor = 0.5 ** ((self.today - player.form_day) / FORM_HALF_LIFE)
                weight = player.form_weight * factor
                value = FORM_GAIN * player.form_sum * factor / (weight + FORM_PRIOR)
                rating = self.rating(pid)[0] if FORM_ABSORBED and player.form_rc_weight > 0 else None
                if rating is not None:
                    gained = rating - player.form_rc / player.form_rc_weight
                    absorbed = FORM_ABSORBED * RC_SLOPE * gained * weight / (weight + FORM_PRIOR)
                    if value * absorbed > 0:  # take away what is counted twice, never more
                        value -= math.copysign(min(abs(value), abs(absorbed)), value)
            self._cache[key] = value
        return value

    def _doubles_form(self, pid: str) -> float:
        player = self.players.get(pid)
        if player is None or not player.dbl_weight:
            return 0.0
        factor = 0.5 ** ((self.today - player.dbl_day) / DOUBLES_FORM_HALF_LIFE)
        return player.dbl_sum * factor / (player.dbl_weight * factor + DOUBLES_FORM_PRIOR)

    def _venue(self, pid: str, at_home: bool) -> float:
        player = self.players.get(pid)
        if player is None:
            return 0.0
        home_sum, home_info, away_sum, away_info = player.venue
        gap = home_sum / (home_info + VENUE_PRIOR) - away_sum / (away_info + VENUE_PRIOR)
        return VENUE_WEIGHT * gap / 2.0 * (1.0 if at_home else -1.0)

    def rating_change(self, pid: str) -> float:
        """RC points gained in the last two years, 0 without a long enough history."""
        player = self.players.get(pid)
        if player is None or self.rating_mismatch(pid):
            return 0.0
        now = bisect_left(player.rc_days, self.today) - 1
        if now < 0:
            return 0.0
        then = max(bisect_left(player.rc_days, self.today - TREND_DAYS) - 1, 0)
        if self.today - player.rc_days[then] < TREND_MIN_DAYS:
            return 0.0
        return player.rc_values[now] - player.rc_values[then]

    def _trend(self, pid: str) -> float:
        change = self.rating_change(pid)
        if change >= 0:
            return TREND_RISE * min(max(change - TREND_KNOT, 0.0), TREND_CAP) / 100.0
        return TREND_DROP * min(-change, TREND_CAP) / 100.0

    def rating_mismatch(self, pid: str) -> bool:
        """True when results rule out that the linked RC profile is this player."""
        player = self.players.get(pid)
        if player is None or player.z_games < MISMATCH_MIN_GAMES:
            return False
        return abs(player.z_sum) > MISMATCH_Z * math.sqrt(player.z_var + 0.25)

    def _raw_rating(self, pid: str):
        player = self.players.get(pid)
        if player is None:
            return None, None
        index = bisect_left(player.rc_days, self.today)
        if not index:
            return None, None
        return player.rc_values[index - 1], player.rc_devs[index - 1]

    def rating(self, pid: str):
        """(rating, deviation) known today, None when missing or not this player's."""
        if self.rating_mismatch(pid):
            return None, None
        return self._raw_rating(pid)

    def average_rating(self, player_ids, default: float = 1100.0) -> float:
        values = [r for r in (self.rating(pid)[0] for pid in set(player_ids)) if r is not None]
        if values:
            return sum(values) / len(values)
        seen = [self.players[p] for p in set(player_ids) if p in self.players and self.players[p].level_n]
        return sum(p.level_sum / p.level_n for p in seen) / len(seen) if seen else default

    def features(self, pid: str, level: float | None = None) -> dict:
        rating, deviation = self.rating(pid)
        known = rating is not None
        player = self.players.get(pid)
        if not known:
            rating = player.level_sum / player.level_n if player and player.level_n else (level or 1100.0)
            deviation = MISSING_DEVIATION
        if deviation is None:
            deviation = MISSING_DEVIATION
        games = len(player.days) - bisect_left(player.days, self.today - GAMES_WINDOW_DAYS) if player else 0
        return {
            'rating': rating, 'deviation': deviation, 'known': known, 'games': games,
            'raw_rc': self._raw_rating(pid)[0],
            'extra': (
                EXPERIENCE_WEIGHT * math.log1p(min(games, EXPERIENCE_FULL))
                - DEVIATION_PENALTY * min(max(deviation - DEVIATION_FREE, 0.0), 100.0) / 100.0
                + self._trend(pid)
            ),
        }

    def strength(self, pid: str, level: float | None = None) -> float:
        f = self.features(pid, level)
        return RC_SLOPE * f['rating'] + f['extra'] + self._form(pid)

    # ---- game level --------------------------------------------------------
    @staticmethod
    def _singles_logit(h: dict, a: dict) -> float:
        spread = math.sqrt(1.0 + RC_UNCERTAINTY * (h['deviation'] ** 2 + a['deviation'] ** 2))
        return RC_SLOPE * (h['rating'] - a['rating']) / spread + h['extra'] - a['extra']

    def singles_logit(self, own: str, opp: str, own_is_home: bool | None = True, level: float | None = None) -> float:
        """Win logit for ``own``; None = neutral venue. ``level``: rating assumed for unknown players."""
        if level is None:
            level = self.average_rating((own, opp))
        z = self._singles_logit(self.features(own, level), self.features(opp, level)) + self._form(own) - self._form(opp)
        if own_is_home is not None:
            z += HOME_ADVANTAGE if own_is_home else -HOME_ADVANTAGE
            z += self._venue(own, own_is_home) - self._venue(opp, not own_is_home)
        key, sign = ((own, opp), 1.0) if own < opp else ((opp, own), -1.0)
        record = self.h2h.get(key)
        if record:
            z += H2H_WEIGHT * sign * record[0] / (record[1] + H2H_PRIOR)
        return z

    def _doubles_logit(self, own, opp, level=None, form=True) -> float:
        fo, fp = [self.features(p, level) for p in own], [self.features(p, level) for p in opp]
        strength = lambda f, p: RC_SLOPE * f['rating'] + f['extra'] + self._form(p)
        diff = (sum(strength(f, p) for f, p in zip(fo, own)) - sum(strength(f, p) for f, p in zip(fp, opp))) / 2.0
        spread = math.sqrt(1.0 + DOUBLES_UNCERTAINTY * sum(f['deviation'] ** 2 for f in fo + fp))
        z = DOUBLES_SLOPE * diff / spread
        if form:
            z += DOUBLES_FORM_WEIGHT * (sum(map(self._doubles_form, own)) - sum(map(self._doubles_form, opp)))
        return z

    def doubles_logit(self, own, opp, own_is_home: bool | None = True, level: float | None = None) -> float:
        if level is None:
            level = self.average_rating((*own, *opp))
        z = self._doubles_logit(own, opp, level)
        if own_is_home is not None:
            z += DOUBLES_HOME if own_is_home else -DOUBLES_HOME
        return z


def replay(engine: StrengthEngine, singles, doubles, until: int, on_week=None) -> None:
    """Learn from all games before day ``until`` in weekly batches (Monday based)."""
    weeks = defaultdict(lambda: ([], []))
    for row in singles:
        if row[1] < until:
            weeks[row[1] // 7 * 7][0].append(row)
    for row in doubles:
        if row[0] < until:
            weeks[row[0] // 7 * 7][1].append(row)
    for week in sorted(weeks):
        engine.set_day(week)
        if on_week is not None:
            on_week(week)
        engine.add_week(*weeks[week])
    engine.set_day(until)
