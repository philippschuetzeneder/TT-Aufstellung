"""Who plays for a team, in which order, with which doubles - learned from past line-ups.

Three small choice models (conditional logits), fitted on 2023/24-2024/25:
quartets(): probability of every possible quartet of the squad, also new ones;
orders():   probability of the 24 orders of a quartet;
doubles():  probability of the 6 ways to form and place the two doubles.
Ages count in rounds of the team concerned, never in calendar days.
"""

from __future__ import annotations

import math
from collections import defaultdict
from itertools import combinations, permutations

ORDERS = tuple(permutations(range(4)))
# Splits by strength rank (0 = strongest): first pair plays game 5, second pair game 10.
_SPLITS = (((0, 1), (2, 3)), ((0, 2), (1, 3)), ((0, 3), (1, 2)))
DOUBLES_OPTIONS = _SPLITS + tuple((b, a) for a, b in _SPLITS)

SQUAD_WINDOW_DAYS = 730
MAX_POOL = 16

# recent share (2 / 8 rounds), share this season, missed last/second last, rounds since last use,
# share of recent matches for other teams, not used yet this season, weeks since last match
QUARTET_WEIGHTS = (1.00, 1.02, 1.72, 0.0, 0.07, -0.23, -0.45, -0.64, -0.17)
ORDER_WEIGHTS = (0.32, 0.29, 0.07, 0.92, 0.47, 0.29, 0.21, 0.49, 0.20, 0.34, 0.04, 0.185)
DOUBLES_WEIGHTS = (0.76, 0.117, 0.061, 0.44, 0.16, 0.07, -0.585)


def _softmax(scores):
    top = max(scores)
    values = [math.exp(s - top) for s in scores]
    total = sum(values)
    return [v / total for v in values]


class LineupModel:
    def __init__(self):
        self.team_sides = defaultdict(list)      # team -> [(day, season, ids in order)]
        self.player_slots = defaultdict(list)    # player -> [(team, team round, position, day)]
        self.quartet_orders = defaultdict(list)  # frozenset -> [(team, team round, ids in order)]
        self.pair_games = defaultdict(list)      # frozenset(pair) -> [(team, team round, game 5/10)]

    def add_side(self, team, day, season, ids, doubles=None) -> None:
        """``ids``: players on positions A-D / 1-4 (None = missing); doubles: (pair game 5, pair game 10)."""
        round_no = len(self.team_sides[team])
        self.team_sides[team].append((day, season, tuple(ids)))
        for position, pid in enumerate(ids):
            if pid is not None:
                self.player_slots[pid].append((team, round_no, position, day))
        if None not in ids:
            self.quartet_orders[frozenset(ids)].append((team, round_no, tuple(ids)))
        if doubles:
            for game, pair in zip((5, 10), doubles):
                if pair:
                    self.pair_games[frozenset(pair)].append((team, round_no, game))

    def _age(self, team, round_no) -> int:
        return len(self.team_sides[team]) - 1 - round_no

    # ---- who plays ---------------------------------------------------------
    def squad(self, team, day):
        """Players used by the team in the last two years, latest first."""
        seen = []
        for match_day, _, ids in reversed(self.team_sides.get(team, ())):
            if match_day < day - SQUAD_WINDOW_DAYS:
                break
            seen.extend(p for p in ids if p is not None and p not in seen)
        return seen

    def quartet_features(self, team, day, season, pool):
        sides = [s for s in self.team_sides.get(team, ()) if s[0] >= day - SQUAD_WINDOW_DAYS]
        newest = [set(s[2]) for s in reversed(sides)]
        this_season = [set(s[2]) for s in sides if s[1] == season]
        norm2 = sum(0.5 ** (i / 2) for i in range(len(newest))) or 1.0
        norm8 = sum(0.5 ** (i / 8) for i in range(len(newest))) or 1.0
        rows = []
        for pid in pool:
            used = [i for i, ids in enumerate(newest) if pid in ids]
            season_uses = sum(pid in ids for ids in this_season)
            slots = self.player_slots.get(pid, ())
            recent = slots[-6:]
            rows.append((
                sum(0.5 ** (i / 2) for i in used) / norm2,
                sum(0.5 ** (i / 8) for i in used) / norm8,
                (season_uses + 0.5) / (len(this_season) + 1) if this_season else 0.0,
                0.0,
                1.0 if 1 in used else 0.0,
                math.log1p(used[0] if used else len(newest)),
                sum(s[0] != team for s in recent) / len(recent) if recent else 0.0,
                1.0 if this_season and not season_uses else 0.0,
                min((day - slots[-1][3]) / 100.0, 4.0) if slots else 4.0,
            ))
        return rows

    def quartets(self, team, day, season, known=(), extra_pool=()):
        """[(probability, ids)] over all quartets containing ``known``, most likely first."""
        known = list(dict.fromkeys(known))
        pool = self.squad(team, day)
        pool += [p for p in extra_pool if p not in pool]
        features = dict(zip(pool, self.quartet_features(team, day, season, pool)))
        pool.sort(key=lambda p: -(features[p][0] + features[p][1]))
        pool = known + [p for p in pool if p not in known][:MAX_POOL - len(known)]
        if len(pool) < 4:
            return []
        utility = [
            sum(w * x for w, x in zip(QUARTET_WEIGHTS, features[p])) if p in features else 0.0 for p in pool
        ]
        base = tuple(range(len(known)))
        groups = [base + rest for rest in combinations(range(len(known), len(pool)), 4 - len(known))]
        probabilities = _softmax([sum(utility[i] for i in g) for g in groups])
        return sorted(((p, tuple(pool[i] for i in g)) for p, g in zip(probabilities, groups)), key=lambda x: (-x[0], x[1]))

    # ---- order -------------------------------------------------------------
    def order_features(self, team, ids, strengths):
        mean = sum(strengths) / 4.0
        rank = {i: r for r, i in enumerate(sorted(range(4), key=lambda i: (-strengths[i], ids[i])))}

        def share(pid, half_life, same_team, prior):
            counts = [0.0] * 4
            for slot_team, round_no, position, _ in self.player_slots.get(pid, ()):
                if not same_team or slot_team == team:
                    counts[position] += 0.5 ** (self._age(slot_team, round_no) / half_life)
            total = sum(counts) + prior
            return [math.log((c + prior / 4.0) / total) for c in counts]

        team_share = [share(p, 3.0, True, 1.0) for p in ids]
        long_share = [share(p, 20.0, False, 1.0) for p in ids]
        joint = defaultdict(float)
        for side_team, round_no, order in self.quartet_orders.get(frozenset(ids), ()):
            joint[order] += 0.5 ** (self._age(side_team, round_no) / 6.0)
        joint_total = sum(joint.values())
        rows = []
        for order in ORDERS:
            r = [rank[i] for i in order]
            rows.append((
                strengths[order[0]] - mean, strengths[order[1]] - mean, strengths[order[2]] - mean,
                float(r[0] == 0), float(r[0] == 1), float(r[1] == 1), float(r[2] == 2), float(r[3] == 3), float(r[3] == 2),
                sum(team_share[i][q] for q, i in enumerate(order)),
                sum(long_share[i][q] for q, i in enumerate(order)),
                math.log((joint.get(tuple(ids[i] for i in order), 0.0) + 0.05) / (joint_total + 1.2)),
            ))
        return rows

    def orders(self, team, ids, strengths):
        """Probabilities parallel to ORDERS (index tuples into ``ids``)."""
        return _softmax([sum(w * x for w, x in zip(ORDER_WEIGHTS, row)) for row in self.order_features(team, ids, strengths)])

    # ---- doubles -----------------------------------------------------------
    def doubles_features(self, ids, strengths):
        ranked = sorted(range(4), key=lambda i: (-strengths[i], ids[i]))
        s = [strengths[i] for i in ranked]

        def used(pair, game=None):
            key = frozenset(ids[ranked[i]] for i in pair)
            return sum(
                0.5 ** (self._age(team, round_no) / 6.0)
                for team, round_no, g in self.pair_games.get(key, ()) if game is None or g == game
            )

        rows = []
        for a, b in DOUBLES_OPTIONS:
            fa, fb = used(a), used(b)
            rows.append((
                math.log(fa + 0.15) + math.log(fb + 0.15),
                math.log(used(a, 5) + 0.15) - math.log(used(a, 10) + 0.15)
                + math.log(used(b, 10) + 0.15) - math.log(used(b, 5) + 0.15),
                (s[a[0]] + s[a[1]] - s[b[0]] - s[b[1]]) / 2.0,
                float(a == (0, 1)), float(b == (0, 1)), float((0, 2) in (a, b)), float(max(fa, fb) > 0),
            ))
        return ranked, rows

    def doubles(self, ids, strengths):
        """[(probability, pair game 5, pair game 10)], most likely first."""
        ranked, rows = self.doubles_features(ids, strengths)
        probabilities = _softmax([sum(w * x for w, x in zip(DOUBLES_WEIGHTS, row)) for row in rows])
        pick = lambda pair: tuple(ids[ranked[i]] for i in pair)
        return sorted(((p, pick(a), pick(b)) for p, (a, b) in zip(probabilities, DOUBLES_OPTIONS)), key=lambda x: (-x[0], x[1]))
