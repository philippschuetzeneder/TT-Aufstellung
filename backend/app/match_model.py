"""Exact team result for all 24 own orders against a distribution of opponent line-ups.

Every position meets three of the four opponents and skips exactly one
(A never meets 4, B never 3, C never 2, D never 1). Win, draw and loss do not
depend on the sequence of the games, only on who skips whom, so one quartet
needs just 24 evaluations however many orders both teams can choose.

The 14 games of an evening are not independent (form of the day, balls, hall):
a shared normal shift with DAY_FORM_SD, fitted on real results, covers that.
"""

from __future__ import annotations


from .lineup_model import ORDERS
from .strength_engine import sigmoid

DAY_FORM_SD = 0.40
# Gauss-Hermite nodes and weights for a standard normal variable.
_NODES = (
    (-2.8569700138728056, 0.011257411327720691),
    (-1.355626179974266, 0.2220759220056126),
    (0.0, 0.5333333333333333),
    (1.355626179974266, 0.2220759220056126),
    (2.8569700138728056, 0.011257411327720691),
)


def _three_games(p, q, r):
    """Distribution of wins (0-3) in three games."""
    a, b, c = 1.0 - p, 1.0 - q, 1.0 - r
    return (a * b * c, p * b * c + a * q * c + a * b * r, p * q * c + p * b * r + a * q * r, p * q * r)


def _join(x, y):
    out = [0.0] * (len(x) + len(y) - 1)
    for i, a in enumerate(x):
        for k, b in enumerate(y):
            out[i + k] += a * b
    return out


def _with_doubles(dist, d1, d2):
    """(win, draw) of 12 singles plus two doubles; 8 of 14 wins, 7 draws."""
    both, one, none = d1 * d2, d1 * (1.0 - d2) + d2 * (1.0 - d1), (1.0 - d1) * (1.0 - d2)
    tail8 = sum(dist[8:])
    win = none * tail8 + one * (tail8 + dist[7]) + both * (tail8 + dist[7] + dist[6])
    return win, none * dist[7] + one * dist[6] + both * dist[5]


def skip_outcomes(singles_logits, doubles_logits):
    """singles_logits[i][j]: own i vs opponent j. doubles_logits: list of (logit, logit).

    Returns {skip: [(win, draw) per doubles variant]}; skip[i] = opponent that own i does not meet."""
    tables = []
    for node, weight in _NODES:
        shift = DAY_FORM_SD * node
        # Wins of each own player for every opponent skipped, then of players 1+2 and 3+4.
        single = []
        for row in singles_logits:
            p = [sigmoid(z + shift) for z in row]
            single.append([_three_games(*(p[j] for j in range(4) if j != skipped)) for skipped in range(4)])
        pairs = [
            {(a, b): _join(single[i][a], single[i + 1][b]) for a in range(4) for b in range(4) if a != b}
            for i in (0, 2)
        ]
        tables.append((weight, pairs, [(sigmoid(a + shift), sigmoid(b + shift)) for a, b in doubles_logits]))
    result = {}
    for skip in ORDERS:
        totals = [[0.0, 0.0] for _ in doubles_logits]
        for weight, pairs, doubles in tables:
            dist = _join(pairs[0][skip[0], skip[1]], pairs[1][skip[2], skip[3]])
            for total, (d1, d2) in zip(totals, doubles):
                win, draw = _with_doubles(dist, d1, d2)
                total[0] += weight * win
                total[1] += weight * draw
        result[skip] = [tuple(t) for t in totals]
    return result


def skip_of(own_order, opp_order):
    """own_order[pos] = own index, opp_order[pos] = opponent index."""
    skip = [0] * 4
    for position in range(4):
        skip[own_order[position]] = opp_order[3 - position]
    return tuple(skip)


def evaluate_orders(quartets, own_variants: int):
    """quartets: [(probability, singles_logits, order_probabilities, [(p, [(z5, z10) per own variant])])].

    Returns {(own_order, variant): (win, draw, loss)} for all 24 orders and own doubles variants."""
    totals = {(order, v): [0.0, 0.0] for order in ORDERS for v in range(own_variants)}
    mass = 0.0
    for probability, singles, order_probabilities, doubles in quartets:
        flat = [pair for _, variants in doubles for pair in variants]
        outcomes = skip_outcomes(singles, flat)
        merged = {}
        for skip, values in outcomes.items():
            sums = [[0.0, 0.0] for _ in range(own_variants)]
            for index, (p, variants) in enumerate(doubles):
                for v in range(own_variants):
                    win, draw = values[index * own_variants + v]
                    sums[v][0] += p * win
                    sums[v][1] += p * draw
            merged[skip] = sums
        for own_order in ORDERS:
            for opp_order, p_order in zip(ORDERS, order_probabilities):
                sums = merged[skip_of(own_order, opp_order)]
                weight = probability * p_order
                for v in range(own_variants):
                    totals[(own_order, v)][0] += weight * sums[v][0]
                    totals[(own_order, v)][1] += weight * sums[v][1]
        mass += probability
    return {k: (w / mass, d / mass, max(0.0, 1.0 - (w + d) / mass)) for k, (w, d) in totals.items()} if mass else {}
