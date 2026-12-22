"""Fitted strength, line-up and match models."""

from __future__ import annotations

import random
from datetime import date
from itertools import product

import pytest

from app import lineup_analysis, match_model
from app.analysis_service import _build_game_probs, _schedule_for_orientation, _team_result_distribution
from app.engine_service import Models, _pair_from_label, day_number
from app.lineup_model import ORDERS, LineupModel
from app.strength_engine import HOME_ADVANTAGE, StrengthEngine, replay, sigmoid


def _engine(ratings, day=700):
    engine = StrengthEngine()
    engine.load_ratings((p, 0, r, d) for p, (r, d) in ratings.items())
    engine.set_day(day)
    return engine


def test_day_numbers_start_on_monday():
    assert day_number(date(2026, 12, 21)) % 7 == 0


def test_equal_players_only_differ_by_home_advantage():
    engine = _engine({'a': (1500, 45), 'b': (1500, 45)})
    assert engine.singles_logit('a', 'b', None) == pytest.approx(0)
    assert engine.singles_logit('a', 'b', True) == pytest.approx(HOME_ADVANTAGE)
    assert engine.singles_logit('a', 'b', True) == pytest.approx(-engine.singles_logit('b', 'a', False))


def test_uncertain_rating_counts_less():
    engine = _engine({'sure': (1500, 45), 'unsure': (1500, 150)})
    assert engine.strength('sure') > engine.strength('unsure')


def test_results_move_strength_and_later_games_never_leak():
    ratings = {'a': (1400, 50), 'b': (1400, 50)}
    games = [(1, day, 'a', 'b', 3, 0) for day in range(0, 70, 7)]
    first = _engine(ratings)
    replay(first, games, [], 70)
    assert first.strength('a') > first.strength('b')
    changed = _engine(ratings)
    replay(changed, games + [(2, 70, 'a', 'b', 0, 3)], [], 70)
    assert changed.strength('a') == first.strength('a')


def test_clear_wins_count_more_than_narrow_ones():
    ratings = {'a': (1400, 50), 'b': (1400, 50)}
    clear, narrow = _engine(ratings), _engine(ratings)
    replay(clear, [(1, 0, 'a', 'b', 3, 0)], [], 7)
    replay(narrow, [(1, 0, 'a', 'b', 3, 2)], [], 7)
    assert clear.strength('a') > narrow.strength('a')


def test_foreign_rating_is_detected_and_ignored():
    engine = _engine({'wrong': (1800, 50), **{f'o{i}': (900, 50) for i in range(20)}})
    replay(engine, [(i, i * 7, 'wrong', f'o{i}', 0, 3) for i in range(20)], [], 140)
    assert engine.rating_mismatch('wrong')
    assert engine.rating('wrong') == (None, None)
    assert not engine.rating_mismatch('o1')


def test_result_matches_the_official_game_sequence():
    """Skip-based shortcut = full 14 game simulation, for letters and numbers."""
    rng = random.Random(1)
    singles = [[rng.uniform(-2, 2) for _ in range(4)] for _ in range(4)]
    doubles = (0.3, -0.7)
    outcomes = match_model.skip_outcomes(singles, [doubles])
    for own, opp, letters in product(ORDERS[::5], ORDERS[::7], (True, False)):
        win = draw = 0.0
        for node, weight in match_model._NODES:
            shift = match_model.DAY_FORM_SD * node
            probs = _build_game_probs(
                [sigmoid(singles[own[i]][opp[j]] + shift) for i, j in _schedule_for_orientation(letters)],
                [sigmoid(z + shift) for z in doubles],
            )
            dist = _team_result_distribution(probs)
            win += weight * dist['win']
            draw += weight * dist['draw']
        assert outcomes[match_model.skip_of(own, opp)][0] == pytest.approx((win, draw))


def test_riser_beats_steady_player_with_the_same_rating():
    engine = StrengthEngine()
    engine.load_ratings([
        ('riser', 0, 800, 50), ('riser', 690, 1100, 50),
        ('steady', 0, 1100, 50), ('steady', 690, 1100, 50),
    ])
    engine.set_day(700)
    assert engine.rating_change('riser') == 300
    assert engine.strength('riser') > engine.strength('steady')


def test_personal_home_strength_counts_only_with_a_venue():
    ratings = {'h': (1400, 50), **{f'o{i}': (1400, 50) for i in range(30)}}
    engine = _engine(ratings)
    games = [(i, i * 7, 'h', f'o{i}', 3, 1) if i % 2 else (i, i * 7, f'o{i}', 'h', 3, 1) for i in range(30)]
    replay(engine, games, [], 210)
    assert engine._venue('h', True) > 0 > engine._venue('h', False)
    engine.players['h'].venue, with_venue = [0.0] * 4, engine.singles_logit('h', 'o0', True)
    assert with_venue > engine.singles_logit('h', 'o0', True)


def _history():
    model = LineupModel()
    for week in range(12):
        ids = ('p1', 'p2', 'p3', 'p4') if week % 3 else ('p1', 'p2', 'p3', 'p5')
        model.add_side('T 1', week * 7, '2026/2027', ids, (('p1', 'p2'), ('p3', ids[3])))
    return model


def test_quartets_are_a_distribution_and_respect_known_players():
    model = _history()
    quartets = model.quartets('T 1', 84, '2026/2027')
    assert sum(p for p, _ in quartets) == pytest.approx(1)
    assert set(quartets[0][1]) == {'p1', 'p2', 'p3', 'p4'}
    known = model.quartets('T 1', 84, '2026/2027', known=['p5'])
    assert all('p5' in ids for _, ids in known)
    assert any(set(ids) == {'p1', 'p2', 'p4', 'p5'} for _, ids in quartets), 'new combinations are possible'
    assert model.quartets('unknown', 84, '2026/2027') == []


def test_orders_and_doubles_follow_history():
    model = _history()
    ids, strengths = ('p1', 'p2', 'p3', 'p4'), [1.0, 1.0, 1.0, 1.0]
    orders = model.orders('T 1', ids, strengths)
    assert sum(orders) == pytest.approx(1)
    assert ORDERS[orders.index(max(orders))] == (0, 1, 2, 3)
    best = model.doubles(ids, strengths)[0]
    assert set(best[1]) == {'p1', 'p2'}


def test_doubles_label_needs_exactly_two_players():
    side = [('1', 'Maier Hans'), ('2', 'Müller Jörg'), ('3', 'Huber Franz')]
    assert _pair_from_label('Maier Hans Müller Jörg', side) == ('1', '2')
    assert _pair_from_label('Maier Hans', side) is None


@pytest.fixture()
def models():
    own = {f'o{i}': (1500 - 100 * i, 50) for i in range(4)}
    opp = {f'p{i}': (1550 - 100 * i, 50) for i in range(1, 6)}
    engine = _engine({**own, **opp}, day=84)
    return Models(engine, _history(), {p: f'{p} Vorname' for p in (*own, *opp)}, date(2026, 12, 1))


OWN = ['o0', 'o1', 'o2', 'o3']


def test_payload_has_what_the_page_reads(models):
    r = lineup_analysis.analyze_fitted(OWN, 'T 1', None, own_is_home=True, models=models)
    best = r['recommendation']
    assert len(r['recommendations']) == 24
    assert best['team_win_probability'] + best['team_draw_probability'] + best['team_loss_probability'] == pytest.approx(1, abs=1e-5)
    assert best['team_win_probability'] == max(x['team_win_probability'] for x in r['recommendations'])
    assert best['doubles']['game5']['players'] and best['doubles']['game10']['players']
    assert best['lineup_spread_pp'] >= best['advantage_vs_strength_lineup_pp'] >= 0
    assert [len(p['expected_singles_matchups']) for p in r['info_summary']['own_players']] == [3] * 4
    assert r['most_likely_opponent']['players'] and r['explanation']['bullets']


def test_edit_mode_scores_the_given_order(models):
    order = ['o3', 'o2', 'o1', 'o0']
    pairs = [['o0', 'o3'], ['o1', 'o2']]
    r = lineup_analysis.analyze_fitted(
        OWN, 'T 1', None, own_is_home=True, fixed_own_order=order, own_double_pairs=pairs, fixed_doubles_on=5, models=models)
    assert r['recommendation']['own_player_ids'] == order
    assert {p['id'] for p in r['recommendation']['doubles']['game5']['players']} == {'o0', 'o3'}
    assert r['optimal_recommendation']['team_win_probability'] >= r['recommendation']['team_win_probability']


def test_home_beats_away_and_unknown_team_falls_back(models):
    home, away = (
        lineup_analysis.analyze_fitted(OWN, 'T 1', None, own_is_home=h, models=models)['recommendation']['team_win_probability']
        for h in (True, False))
    assert home > away
    assert lineup_analysis.analyze_fitted(OWN, 'nobody', None, own_is_home=True, models=models) is None
    with pytest.raises(ValueError):
        lineup_analysis.analyze(OWN[:3], 'T 1')


def test_requests_do_not_wait_for_a_running_build(monkeypatch):
    from app import engine_service

    with engine_service._LOCK:
        assert engine_service.get_models(wait_seconds=0.01) is None
        assert lineup_analysis.analyze_fitted(OWN, 'T 1', None, own_is_home=True) is None


def test_spread_covers_all_opponent_lineups_by_probability(models):
    """Recomputed by hand: every quartet, every order, every doubles choice."""
    r = lineup_analysis.analyze_fitted(OWN, 'T 1', None, own_is_home=True, own_double_pairs=[OWN[:2], OWN[2:]], models=models)
    engine, lineups = models.engine, models.lineups
    quartets, _ = lineup_analysis._opponent_quartets(models, 'T 1', [], engine.today)
    level = engine.average_rating((*OWN, *{p for _, ids in quartets for p in ids}))
    wins = {}
    for probability, ids in quartets:
        strengths = [engine.strength(p, level) for p in ids]
        logits = [[engine.singles_logit(a, b, True, level) for b in ids] for a in OWN]
        for p_doubles, five, ten in lineups.doubles(ids, strengths):
            for first, second in ((OWN[:2], OWN[2:]), (OWN[2:], OWN[:2])):
                pair = (engine.doubles_logit(first, five, True, level), engine.doubles_logit(second, ten, True, level))
                outcomes = match_model.skip_outcomes(logits, [pair])
                for order, p_order in zip(ORDERS, lineups.orders('T 1', ids, strengths)):
                    for own in ORDERS:
                        key = (own, first[0])
                        wins[key] = wins.get(key, 0) + probability * p_doubles * p_order * outcomes[match_model.skip_of(own, order)][0][0]
    assert r['recommendation']['lineup_spread_pp'] == pytest.approx((max(wins.values()) - min(wins.values())) * 100, abs=0.01)
    assert r['recommendation']['team_win_probability'] == pytest.approx(max(wins.values()), abs=1e-5)


def test_public_answer_does_not_describe_the_model(models, monkeypatch):
    monkeypatch.setattr(lineup_analysis, 'get_models', lambda **_: models)
    r = lineup_analysis.analyze(OWN, 'T 1', None, own_is_home=True)

    def keys(value):
        if isinstance(value, dict):
            for k, v in value.items():
                yield k
                yield from keys(v)
        elif isinstance(value, list):
            for v in value:
                yield from keys(v)
    assert not set(keys(r)) & lineup_analysis._PRIVATE_KEYS
    assert r['recommendation']['lineup_spread_pp'] is not None
