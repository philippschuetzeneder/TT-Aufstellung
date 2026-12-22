"""Ratings Central profiles are linked by the weeks played, never by a guess."""

from __future__ import annotations

from datetime import date

from app import rc_identity as ident
from app import rc_matching
from app.rc_identity import Fit, compare, pick


def test_right_namesake_has_events_in_the_match_weeks():
    played = set(range(100, 120))
    right = compare(1, played, played - {105})
    active_namesake = compare(2, played, set(range(80, 130)))
    inactive = compare(3, played, set())
    assert pick([active_namesake, inactive, right]) == right


def test_no_decision_when_unclear():
    played = {1, 2, 3}
    assert pick([]) is None
    assert pick([compare(1, played, set()), compare(2, played, set())]) is None
    assert pick([compare(1, played, {1, 2, 3}), compare(2, played, {1, 2, 3})]) is None


def test_weeks_start_on_monday():
    assert ident.week_of(date(2026, 12, 14)) == ident.week_of(date(2026, 12, 20))
    assert ident.week_of(date(2026, 12, 20)) != ident.week_of(date(2026, 12, 21))


def _search(monkeypatch, ids):
    monkeypatch.setattr(rc_matching, "search_fresh", lambda name: [{"rc_player_id": i, "name": "Huber, Franz"} for i in ids])


def test_new_link_uses_the_weeks(monkeypatch):
    _search(monkeypatch, [1, 2])
    fits = [Fit(1, 0, 5, 30), Fit(2, 5, 5, 0)]
    monkeypatch.setattr(ident, "identify", lambda pid, ids: (pick(fits), fits))
    status, candidate, _ = rc_matching._identify_by_weeks("9", "Huber Franz")
    assert (status, candidate["rc_player_id"]) == ("matched", 2)


def test_new_link_is_refused_when_nobody_fits(monkeypatch):
    _search(monkeypatch, [1])
    fits = [Fit(1, 0, 5, 30)]
    monkeypatch.setattr(ident, "identify", lambda pid, ids: (pick(fits), fits))
    assert rc_matching._identify_by_weeks("9", "Huber Franz")[0] == "ambiguous"


def test_newcomer_with_unique_name_is_linked_before_the_first_rated_week(monkeypatch):
    _search(monkeypatch, [7])
    monkeypatch.setattr(ident, "identify", lambda pid, ids: (None, []))
    assert rc_matching._identify_by_weeks("9", "Huber Franz")[1]["rc_player_id"] == 7


def test_events_of_another_person_are_removed_but_own_readings_stay():
    from datetime import datetime
    from types import SimpleNamespace as Row

    from app.rc_import import _remove_foreign_events

    at = datetime.fromisoformat
    own = Row(observed_at=at("2026-11-08"), imported_at=at("2026-11-09"))
    foreign = Row(observed_at=at("2026-11-15"), imported_at=at("2026-11-16"))
    reading = Row(observed_at=at("2026-11-16"), imported_at=at("2026-11-16T03:00"))

    class Session:
        deleted: list = []

        def query(self, *_): return self
        def filter(self, *_): return self
        def all(self): return [own, foreign, reading]
        def delete(self, row): self.deleted.append(row)

    parsed = {"history": [{"observed_at": "2026-11-08"}]}
    assert _remove_foreign_events(Session(), Row(id=1), parsed) == 1
    assert Session.deleted == [foreign]
    assert _remove_foreign_events(Session(), Row(id=1), {"history": []}) == 0
