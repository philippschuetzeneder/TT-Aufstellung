import pytest


def _import_result(**overrides):
    return {
        "complete": True, "problems": [], "imported": 0, "imported_meids": [],
        "found": [], "checked": 0, "errors": 0, "leagues": [],
    } | overrides


@pytest.fixture
def refresh(monkeypatch):
    """run_data_refresh with everything but the XTTV result stubbed out."""
    from app import data_refresh_service as svc

    monkeypatch.delenv("DATA_REFRESH_NOT_BEFORE", raising=False)
    monkeypatch.setattr(svc, "create_all", lambda: None)
    monkeypatch.setattr(svc, "check_rc_connectivity", lambda **k: (True, "ok"))
    monkeypatch.setattr(svc, "apply_matches_all", lambda **k: {"applied": 0})
    monkeypatch.setattr(svc, "external_ids_from_imported_meids", lambda meids: [])
    monkeypatch.setattr(svc, "external_ids_needing_rc_after_match", lambda **k: [])
    monkeypatch.setattr(svc, "external_ids_without_rc_mapping", lambda ids: [])
    monkeypatch.setattr(
        svc, "_import_rc_for_players", lambda ids: {"imported": 0, "errors": 0, "targets": 0},
    )
    monkeypatch.setattr(svc, "rc_identity_check", lambda **k: {"proposals": [], "relinked": []})
    monkeypatch.setattr(svc, "clear_analysis_runtime_caches", lambda: None)
    monkeypatch.setattr(svc, "refresh_analysis_cache", lambda: {"ok": True})

    def run(**overrides):
        monkeypatch.setattr(svc, "import_missing_reports", lambda: _import_result(**overrides))
        return svc.run_data_refresh()

    run.monkeypatch, run.svc = monkeypatch, svc
    return run


def test_ok_when_import_complete(refresh):
    result = refresh(imported=1, imported_meids=[462271])
    assert result["ok"] is True
    assert result["data_changed"] is True
    assert "error" not in result


def test_not_ok_when_import_reports_problem(refresh):
    result = refresh(complete=False, problems=["XTTV verlangt eine Bot-Prüfung."])
    assert result["ok"] is False
    assert result["schedule_complete"] is False
    assert result["error"] == "XTTV verlangt eine Bot-Prüfung."


def test_partial_import_with_problem_still_counts_as_changed(refresh):
    result = refresh(complete=False, problems=["x"], imported=1, imported_meids=[1])
    assert result["ok"] is False
    assert result["data_changed"] is True


def test_not_ok_when_rc_stale_remains(refresh):
    refresh.monkeypatch.setattr(
        refresh.svc, "external_ids_needing_rc_after_match", lambda **k: ["99999"],
    )
    result = refresh()
    assert result["schedule_complete"] is True
    assert result["rc_complete"] is False
    assert result["ok"] is False


def test_wrong_rc_links_are_reported_but_do_not_fail_the_run(refresh):
    refresh.monkeypatch.setattr(refresh.svc, "rc_identity_check", lambda **k: {"proposals": [{"name": "X"}], "relinked": []})
    result = refresh()
    assert result["ok"] is True
    assert "RC-Zuordnungen" in result["warning"]


def test_broken_identity_check_does_not_fail_the_run(refresh):
    def boom(**_):
        raise RuntimeError("RC down")
    refresh.monkeypatch.setattr(refresh.svc, "rc_identity_check", boom)
    assert refresh()["ok"] is True
