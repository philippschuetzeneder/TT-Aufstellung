"""Line-up recommendation on top of the fitted models (same payload as analysis_service).

``analyze`` answers the public /api/analysis. If the fitted models cannot be
used, the previous calculation in analysis_service answers instead.
"""

from __future__ import annotations

import logging
import time
from datetime import date

from . import analysis_service as legacy
from .analysis_service import (
    SINGLE_GAME_NUMBERS,
    SINGLE_GAME_PROBABILITY_INDICES,
    _build_doubles_advice,
    _build_game_probs,
    _doubles_game_block,
    _format_match_score_display,
    _game_play_probabilities,
    _normalize_own_double_pairs,
    _player_short_name,
    _players_for_ids,
    _resolve_own_doubles_for_games,
    _schedule_for_orientation,
    _team_result_distribution,
)
from .db import SessionLocal
from .engine_service import Models, day_number, get_models
from .lineup_model import ORDERS
from .match_model import _NODES, DAY_FORM_SD, evaluate_orders
from .player_analysis_service import current_season
from .strength_engine import RC_SLOPE, sigmoid

log = logging.getLogger(__name__)
MODEL_VERSION = 'fitted-v38'
MAX_QUARTETS = 20
QUARTET_COVERAGE = 0.97
DETAIL_LINEUPS = 12


def analyze(own_player_ids, opponent_team, actual_opponent_ids=None, opponent_limit=24, **options):
    try:
        result = analyze_fitted(own_player_ids, opponent_team, actual_opponent_ids, **options)
        if result is not None:
            return public_view(result)
    except ValueError:
        raise
    except Exception:  # noqa: BLE001 - an answer from the previous model beats none
        log.exception('Fitted model failed, using the previous calculation')
    return public_view(legacy.analyze_lineup(own_player_ids, opponent_team, actual_opponent_ids, opponent_limit, **options))


_PRIVATE_KEYS = frozenset({
    'model', 'data_quality', 'opponent_set_source', 'detail', 'model_probability', 'ranking_team_win_probability',
    'opponent_weighted', 'form_rc_points', 'scenario_variants', 'scenario_sharpening_alpha', 'orientation',
    'analysis_time_budget_seconds', 'stats_window_years', 'opponent_pool_years', 'opponent_pool_size',
    'pair_strong', 'pair_weak', 'strong_on_game10_probability',
})


def public_view(value):
    """The answer without anything that describes how it was calculated."""
    if isinstance(value, dict):
        return {k: public_view(v) for k, v in value.items() if k not in _PRIVATE_KEYS}
    if isinstance(value, list):
        return [public_view(v) for v in value]
    return value


def _validate(own, opponent_team, known, fixed, fixed_doubles_on):
    if len(own) != 4 or len(set(own)) != 4:
        raise ValueError('exactly four different own_player_ids are required')
    if fixed is not None and (len(fixed) != 4 or set(fixed) != set(own)):
        raise ValueError('fixed_own_order must contain the same four own_player_ids')
    if fixed_doubles_on is not None and int(fixed_doubles_on) not in (5, 10):
        raise ValueError('fixed_doubles_on must be 5 or 10')
    if not opponent_team:
        raise ValueError('opponent_team is required')
    if len(known) > 4 or len(set(known)) != len(known):
        raise ValueError('up to four different known_opponent_ids are allowed')


def _style_shift(own, opponents):
    """Optional beta switch: bonus per pairing from results against a playing style."""
    with SessionLocal() as db:
        ids = list({*own, *opponents})
        profiles = {}
        ref_date = legacy._reference_date(db)
        _, profiles, _ = legacy._load_player_profiles(db, ids, ref_date)
        legacy._augment_profiles_spieltyp(db, ids, profiles, ref_date)
    empty = legacy._empty_profile()
    return {
        (a, b): 4.0 * (
            legacy._style_component(profiles.get(a, empty), profiles.get(b, empty))
            - legacy._style_component(profiles.get(b, empty), profiles.get(a, empty))
        ) for a in own for b in opponents
    }


def _opponent_quartets(models: Models, team, known, day):
    """[(probability, ids)] normalised, the likeliest ones that matter."""
    if len(known) == 4:
        return [(1.0, tuple(known))], 'known-quartet'
    found = models.lineups.quartets(team, day, current_season(), known)
    kept, covered = [], 0.0
    for probability, ids in found[:MAX_QUARTETS]:
        kept.append((probability, ids))
        covered += probability
        if covered >= QUARTET_COVERAGE:
            break
    return [(p / covered, ids) for p, ids in kept] if covered else [], 'fitted-squad-model'


def analyze_fitted(
    own_player_ids, opponent_team, actual_opponent_ids=None, *, own_is_home=None, use_spieltyp=False,
    own_double_pairs=None, stronger_double_pair=1, own_team=None, opponent_on_letters=None,
    fixed_own_order=None, fixed_doubles_on=None, models: Models | None = None,
):
    started = time.monotonic()
    own = [str(x) for x in own_player_ids]
    known = [str(x) for x in actual_opponent_ids or []]
    fixed = None if fixed_own_order is None else [str(x) for x in fixed_own_order]
    _validate(own, opponent_team, known, fixed, fixed_doubles_on)

    models = models or get_models(wait_seconds=1.0)
    if models is None:
        return None  # still building after a restart: the previous model answers meanwhile
    engine, lineups, names = models.engine, models.lineups, dict(models.names)
    quartets, source = _opponent_quartets(models, opponent_team, known, engine.today)
    if not quartets:
        return None  # squad too small: the previous model has fallbacks and warnings for that
    warnings = []
    opponents = list(dict.fromkeys(p for _, ids in quartets for p in ids))
    for pid in (*own, *opponents):
        names.setdefault(pid, f'Spieler {pid}')
    level = engine.average_rating((*own, *opponents))
    for pid in own:
        if engine.rating_mismatch(pid):
            warnings.append(
                f'RC-Wert von {names[pid]} passt nicht zu den Ergebnissen (vermutlich gleichnamiger Spieler) '
                'und wird nicht verwendet.',
            )

    # Own doubles: the user picks pairs, the model decides which one plays game 5.
    rc = {p: engine.features(p, level) for p in (*own, *opponents)}
    pairs_profiles = {p: {**legacy._empty_profile(), 'rc_rating': rc[p]['rating']} for p in own}
    pair_a, pair_b = _normalize_own_double_pairs(own, own_double_pairs, pairs_profiles)
    if fixed is not None and own_double_pairs is not None:
        variants = {5: (pair_a, pair_b), 10: (pair_a, pair_b)}  # edit mode sends "game 5;game 10"
    else:
        variants = {on: _resolve_own_doubles_for_games(pair_a, pair_b, on, stronger_double_pair) for on in (5, 10)}
    placements = [int(fixed_doubles_on)] if fixed_doubles_on is not None else [5, 10]

    style = _style_shift(own, opponents) if use_spieltyp else {}
    logits = {
        (a, b): engine.singles_logit(a, b, own_is_home, level) + style.get((a, b), 0.0)
        for a in own for b in opponents
    }
    doubles_cache = {}

    def doubles_logit(pair, opp_pair):
        key = (tuple(sorted(pair)), tuple(sorted(opp_pair)))
        if key not in doubles_cache:
            doubles_cache[key] = engine.doubles_logit(key[0], key[1], own_is_home, level)
        return doubles_cache[key]

    prepared, scenarios = [], []
    for probability, ids in quartets:
        strengths = [engine.strength(p, level) for p in ids]
        order_probabilities = lineups.orders(opponent_team, ids, strengths)
        doubles = lineups.doubles(ids, strengths)
        prepared.append((
            probability,
            [[logits[(a, b)] for b in ids] for a in own],
            order_probabilities,
            [(p, [(doubles_logit(variants[on][0], five), doubles_logit(variants[on][1], ten)) for on in placements])
             for p, five, ten in doubles],
        ))
        for order, p_order in zip(ORDERS, order_probabilities):
            scenarios.append((probability * p_order, tuple(ids[i] for i in order), doubles))
    scenarios.sort(key=lambda s: (-s[0], s[1]))
    outcomes = evaluate_orders(prepared, len(placements))

    def entry(order):
        by_place = {on: outcomes[(order, v)] for v, on in enumerate(placements)}
        best = max(placements, key=lambda on: (by_place[on][0], by_place[on][1]))
        win, draw, loss = by_place[best]
        ids = [own[i] for i in order]
        return {
            'own_player_ids': ids,
            'players': [names[p] for p in ids],
            'team_win_probability': round(win, 6),
            'team_draw_probability': round(draw, 6),
            'team_loss_probability': round(loss, 6),
            'recommended_doubles_on': best,
            'doubles_win_probability_on_5': round(by_place.get(5, by_place[best])[0], 6),
            'doubles_win_probability_on_10': round(by_place.get(10, by_place[best])[0], 6),
            'ranking_team_win_probability': round(win, 6),
        }

    ranked = sorted((entry(o) for o in ORDERS), key=lambda x: (-x['team_win_probability'], -x['team_draw_probability'], x['own_player_ids']))
    optimum = ranked[0]
    evaluated = ranked if fixed is None else [next(x for x in ranked if x['own_player_ids'] == fixed)]
    recommendation = evaluated[0]
    reference = recommendation['team_win_probability']
    for rank, item in enumerate(evaluated, 1):
        item['rank'] = rank
        item['loss_pp_vs_optimal'] = round(max(0.0, reference - item['team_win_probability']) * 100, 2)

    # Details of the shown order: every game against the mix of likely opponents.
    on_letters = (own_is_home is not False) if opponent_on_letters is None else not bool(opponent_on_letters)
    schedule = _schedule_for_orientation(on_letters)
    placement = recommendation['recommended_doubles_on']
    detail = _game_details(
        recommendation['own_player_ids'], scenarios, logits, schedule, variants[placement], doubles_logit,
    )
    recommendation['expected_own_wins'], recommendation['expected_opponent_wins'] = detail['expected_wins']
    recommendation['expected_score_display'] = _format_match_score_display(
        recommendation['team_win_probability'], *detail['expected_wins'],
        loss_prob=recommendation['team_loss_probability'], draw_prob=recommendation['team_draw_probability'],
    )
    strength_order = sorted(own, key=lambda p: -rc[p]['rating'])
    if fixed is None:
        strength_item = next(x for x in ranked if x['own_player_ids'] == strength_order)
        recommendation['advantage_vs_strength_lineup_pp'] = strength_item['loss_pp_vs_optimal']
    else:
        recommendation['advantage_vs_strength_lineup_pp'] = None
    recommendation['strength_lineup_player_ids'] = strength_order
    # Best against worst own line-up, over all opponent line-ups weighted by their probability.
    all_wins = [w for w, _, _ in outcomes.values()]
    recommendation['lineup_spread_pp'] = round((max(all_wins) - min(all_wins)) * 100, 2)

    doubles_advice = _build_doubles_advice(recommendation, names, own_double_pairs, stronger_double_pair, pairs_profiles)
    if fixed is not None:
        doubles_advice['game5'] = _doubles_game_block(variants[placement][0], names)
        doubles_advice['game10'] = _doubles_game_block(variants[placement][1], names)
    recommendation['doubles'] = {'game5': doubles_advice['game5'], 'game10': doubles_advice['game10']}

    predictions = [{
        'player_ids': list(order),
        'players': _players_for_ids(order, names),
        'probability': round(probability, 6),
        'model_probability': round(probability, 6),
        'doubles': {
            'game5': _doubles_game_block(doubles[0][1], names),
            'game10': _doubles_game_block(doubles[0][2], names),
        },
    } for probability, order, doubles in scenarios[:DETAIL_LINEUPS]]

    second = evaluated[1]['team_win_probability'] if len(evaluated) > 1 else reference
    info = _info_summary(
        engine, recommendation, names, rc, detail, own, opponents, known or list(scenarios[0][1]),
        opponent_team, source, len(scenarios), round((reference - second) * 100, 2),
    )
    reference_date = models.last_match or date.today()
    elapsed = time.monotonic() - started
    return {
        'ok': True,
        'phase': 'C' if len(known) == 4 and opponent_on_letters is not None else ('B' if known else 'A'),
        'warnings': warnings,
        'known_opponent_ids': known,
        'known_opponent_count': len(known),
        'analysis_elapsed_seconds': round(elapsed, 3),
        'analysis_time_budget_seconds': legacy.MAX_ANALYSIS_SECONDS,
        'own_is_home': own_is_home,
        'opponent_direction_known': opponent_on_letters is not None,
        'opponent_on_letters': opponent_on_letters,
        'use_spieltyp': use_spieltyp,
        'opponent_team': opponent_team,
        'own_player_ids': own,
        'opponent_set_source': source,
        'recommendation': recommendation,
        'recommendations': evaluated,
        **({'optimal_recommendation': optimum} if fixed is not None else {}),
        'explanation': _explanation(recommendation, ranked, names, detail),
        'doubles_advice': doubles_advice,
        'info_summary': info,
        'opponent_predictions': predictions,
        'most_likely_opponent': predictions[0],
        'model': {'version': MODEL_VERSION, 'win_target': legacy.WIN_TARGET, 'total_games': legacy.TOTAL_GAMES},
        'data_quality': {
            'scenario_variants': len(scenarios),
            'own_orders_evaluated': len(ranked),
            'reference_date': reference_date.isoformat(),
            'opponent_set_source': source,
            'opponent_pool_size': len(lineups.squad(opponent_team, engine.today)),
            'runtime_seconds': round(elapsed, 4),
        },
    }


def _game_details(own_order, scenarios, logits, schedule, own_pairs, doubles_logit):
    """Per game: win chance, chance to be played, opponent mix; plus expected game wins."""
    top = scenarios[:DETAIL_LINEUPS]
    mass = sum(p for p, _, _ in top)
    games = [0.0] * 14
    played = [0.0] * 14
    won = [0.0] * 14
    expected = [0.0, 0.0]
    for probability, order, doubles in top:
        singles = [logits[(own_order[i], order[j])] for i, j in schedule]
        pairs = [doubles_logit(own_pairs[0], doubles[0][1]), doubles_logit(own_pairs[1], doubles[0][2])]
        base = _build_game_probs(singles, pairs)
        for node, weight in _NODES:
            probs = [sigmoid(z + DAY_FORM_SD * node) for z in base]
            share = probability / mass * weight
            dist = _team_result_distribution(probs)
            expected[0] += share * dist['expected_own_wins']
            expected[1] += share * dist['expected_opponent_wins']
            for i, (p, reach) in enumerate(zip(probs, _game_play_probabilities(probs))):
                games[i] += share * p
                played[i] += share * reach
                won[i] += share * reach * p
    mixes = []
    for i, j in schedule:
        mix = {}
        chance = 0.0
        for probability, order, _ in scenarios:
            mix[order[j]] = mix.get(order[j], 0.0) + probability
            chance += probability * sigmoid(logits[(own_order[i], order[j])])
        mixes.append((i, sorted(mix.items(), key=lambda x: (-x[1], x[0])), chance))
    return {
        'games': games, 'played': played, 'won': won, 'mixes': mixes,
        'expected_wins': (round(expected[0], 3), round(expected[1], 3)),
    }


def _info_summary(engine, recommendation, names, rc, detail, own, opponents, shown_opponents, team, source, variants, margin):
    order = recommendation['own_player_ids']
    players = []
    for position, pid in enumerate(order):
        matchups, expected = [], 0.0
        for single, (index, mix, chance) in enumerate(detail['mixes']):
            if index != position:
                continue
            game = SINGLE_GAME_PROBABILITY_INDICES[single]
            expected += detail['won'][game]
            likely = [(p, w) for p, w in mix if w >= 0.05] or mix[:1]
            label = names[mix[0][0]] if mix[0][1] > 0.995 else ' · '.join(
                f'{_player_short_name(names[p])} {w * 100:.0f} %' for p, w in likely[:4]
            ) + (' · …' if len(likely) < len(mix) else '')
            matchups.append({
                'game_number': SINGLE_GAME_NUMBERS[single],
                'opponent_display': label,
                'opponent_scenario_mix': len(mix) > 1,
                'opponent_weighted': [{'player_id': p, 'name': names[p], 'weight': round(w, 4)} for p, w in mix],
                'win_probability': round(chance, 3),
                'played_probability': round(detail['played'][game], 6),
            })
        matchups.sort(key=lambda m: m['game_number'])
        players.append({
            'player_id': pid,
            'player_name': names[pid],
            'lineup_position': 'ABCD'[position],
            'rc_rating': round(rc[pid]['rating'], 1) if rc[pid]['known'] else None,
            'form_rc_points': round(engine._form(pid) / RC_SLOPE),
            'expected_singles_wins': int(round(expected)),
            'expected_singles_wins_raw': round(expected, 2),
            'expected_singles_matchups': matchups,
        })
    own_rc = [rc[p]['rating'] for p in own if rc[p]['known']]
    opp_ids = shown_opponents if len(shown_opponents) == 4 else opponents[:4]
    opp_rc = [rc[p]['rating'] for p in opp_ids if rc[p]['known']]
    h2h = sum(1 for a in own for b in opponents if (min(a, b), max(a, b)) in engine.h2h)
    return {
        'own_rc_sum': round(sum(own_rc), 1) if own_rc else None,
        'own_rc_count': len(own_rc),
        'opponent_top_lineup_rc_sum': round(sum(opp_rc), 1) if opp_rc else None,
        'opponent_rc_count': len(opp_rc),
        'own_players': players,
        'opponent_team': team,
        'top_lineup_margin_pp': margin,
        'lineup_spread_pp': recommendation['lineup_spread_pp'],
        'h2h_pairs_with_data': h2h,
        'expected_first_doubles_probability': round(detail['games'][4], 6),
        'expected_second_doubles_probability': round(detail['games'][9], 6),
        'scenario_variants': variants,
        'opponent_set_source': source,
    }


def _explanation(recommendation, ranked, names, detail):
    order = recommendation['own_player_ids']
    percent = lambda v: f'{v * 100:.0f} %'
    singles = [(detail['games'][g], n, i) for g, n, (i, _, _) in zip(
        SINGLE_GAME_PROBABILITY_INDICES, SINGLE_GAME_NUMBERS, detail['mixes'])]
    best, worst = max(singles), min(singles)
    return {
        'headline': ' / '.join(names[p] for p in order) + ' bringt euch die höchste Siegchance.',
        'bullets': [
            'Entscheidend ist, wer auf wen trifft: Diese Reihenfolge verteilt die Duelle am günstigsten für euch.',
            f'Günstigstes Einzel: Spiel {best[1]}, {names[order[best[2]]]} mit {percent(best[0])}. '
            f'Schwierigstes: Spiel {worst[1]}, {names[order[worst[2]]]} mit {percent(worst[0])}.',
            f"Doppel: {percent(detail['games'][4])} in Spiel 5 und {percent(detail['games'][9])} in Spiel 10.",
        ],
        'detail': {
            'first_doubles_probability': round(detail['games'][4], 6),
            'second_doubles_probability': round(detail['games'][9], 6),
        },
    }
