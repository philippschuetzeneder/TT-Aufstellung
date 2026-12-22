import { bindHeaderLeague, bindHeaderRefresh, bindHeaderAdminToken, escapeHtml, fetchAdminRequired, fetchRefreshApi, readStoredLeague, renderHeaderLeague, renderRefreshReport, storeLeague } from './header.mjs';
import { adminRequestHeaders, applyAdminTokenFromUrl } from './admin-auth.mjs';
import { keepFocus } from './focus.mjs';

const DEFAULT_LEAGUE = '411 RK Linz Umg. / MV Mitte';
const DEFAULT_OWN_TEAM = 'Tragwein/Kamig 3';

const state = {
  leagues: [],
  league: DEFAULT_LEAGUE,
  teams: [],
  ownTeam: '',
  opponentTeam: '',
  ownIsHome: true,
  opponentDirection: '',
  useSpieltyp: false,
  doublePair1Ids: [],
  strongerDoublePair: 1,
  doublesSuggestion: null,
  loadError: '',
  ownPlayers: [],
  opponentPlayers: [],
  selectedOwn: [],
  selectedOpp: [],
  result: null,
  optimalResult: null,
  editMode: false,
  editOwnOrder: [],
  editDoubles: null,
  loadingPlayers: false,
  analysisLoading: false,
  pendingScrollToResult: false,
  dataRefreshRunning: false,
  adminRequired: false,
  uiExpanded: {
    why: false,
    moreInfo: false,
    altLineups: false,
    oppLineups: false,
  },
};
const app = document.querySelector('#app');
let doublesSuggestionKey = '';
let teamLoadId = 0;
let editAnalysisTimer = null;

function isPhaseThreeReady() {
  return state.selectedOpp.length === 4 && Boolean(state.opponentDirection);
}

function canAnalyze() {
  if (state.loadingPlayers || state.analysisLoading) return false;
  if (state.selectedOwn.length !== 4 || new Set(state.selectedOwn).size !== 4) return false;
  if (state.selectedOpp.length === 4 && !state.opponentDirection) return false;
  return true;
}

function scrollToResultPanel() {
  requestAnimationFrame(() => {
    document.getElementById('result-panel')?.scrollIntoView({ behavior: 'smooth', block: 'start' });
  });
}

const KEPT_RESULT_NOTE = 'Angezeigt wird das vorherige Ergebnis.';
const ANALYSIS_REQUEST_TIMEOUT_MS = 6000;
const ANALYSIS_REQUEST_RETRY_TIMEOUT_MS = 7000;

async function api(path, { timeoutMs = 5000 } = {}) {
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), timeoutMs);
  try {
    const r = await fetch(path, { signal: controller.signal, headers: adminRequestHeaders() });
    const d = await r.json();
    if (r.status === 401) throw new Error(d.error || 'Admin-Token erforderlich — bitte im Header eintragen.');
    if (!r.ok || d.ok === false) throw new Error(d.message || d.error || 'API error');
    return d;
  } catch (e) {
    if (e.name === 'AbortError') throw new Error('__timeout__');
    if (e.name === 'TypeError' || e.name === 'SyntaxError') throw new Error('Server nicht erreichbar — bitte Verbindung prüfen und erneut versuchen.');
    throw e;
  } finally {
    clearTimeout(timer);
  }
}

function normalizeAnalysisResult(data) {
  if (!data) return data;
  if (!data.recommendation && data.recommendations?.length) {
    data.recommendation = data.recommendations[0];
  }
  return data;
}

/** Without a server answer only the RC order is known — never invent win chances. */
function clientStrengthFallbackResult(reason = '') {
  if (state.selectedOwn.length !== 4) return null;
  const byStrength = [...state.selectedOwn].map(String).sort((a, b) => {
    const pa = state.ownPlayers.find((p) => String(p.id) === a);
    const pb = state.ownPlayers.find((p) => String(p.id) === b);
    const ra = pa?.rc_rating != null && Number.isFinite(Number(pa.rc_rating)) ? Number(pa.rc_rating) : -1;
    const rb = pb?.rc_rating != null && Number.isFinite(Number(pb.rc_rating)) ? Number(pb.rc_rating) : -1;
    return rb - ra;
  });
  const players = byStrength.map((id) => ownNameById(id));
  const recommendation = {
    own_player_ids: byStrength,
    players,
    recommended_doubles_on: 5,
    rank: 1,
  };
  return {
    ok: true,
    phase: state.selectedOpp.length ? 'B' : 'A',
    recommendation,
    recommendations: [recommendation],
    is_fallback: true,
    warnings: [`${reason ? `${reason} ` : ''}Angezeigt wird nur die Reihenfolge nach RC-Stärke, keine berechnete Empfehlung. Bitte erneut berechnen.`],
    opponent_team: state.opponentTeam,
    explanation: {},
  };
}

function isTragweinKamigTeamName(name) {
  return /tragwein/i.test(name || '') && /kamig/i.test(name || '');
}

function tragweinKamigSquadNumber(name) {
  const match = String(name || '').match(/(\d+)\s*$/);
  return match ? Number(match[1]) : 0;
}

function pickOwnTeam(teams) {
  const clubTeams = teams.filter((t) => isTragweinKamigTeamName(t.name));
  if (!clubTeams.length) return '';
  if (clubTeams.length === 1) return clubTeams[0].id;
  const preferred = clubTeams.find((t) => t.id === DEFAULT_OWN_TEAM);
  if (preferred) return preferred.id;
  const sorted = [...clubTeams].sort(
    (a, b) => tragweinKamigSquadNumber(b.name) - tragweinKamigSquadNumber(a.name),
  );
  return sorted[0]?.id || '';
}

function pickOpponentTeam(teams, ownId) {
  if (!ownId) return '';
  return teams.find((t) => t.id !== ownId)?.id || '';
}

function syncHeader() {
  renderHeaderLeague(state.leagues, state.league, {
    disabled: state.loadingPlayers || state.analysisLoading,
    showDataRefresh: true,
    dataRefreshRunning: state.dataRefreshRunning,
    adminRequired: state.adminRequired,
    backHref: '/statistiken.html',
    backLabel: 'Statistiken',
  });
  bindHeaderLeague(onLeagueChange);
  bindHeaderRefresh(runDataRefresh);
  bindHeaderAdminToken();
}

async function runDataRefresh() {
  if (state.dataRefreshRunning) return;
  const confirmed = window.confirm(
    'Daten-Refresh starten? Sucht neue XTTV-Spielberichte und aktualisiert RC nur bei neuen Daten. In der Sommerpause meist schnell. Bei neuen Spielen dauert es länger. Server-Neustart nur wenn etwas importiert wurde.',
  );
  if (!confirmed) return;
  state.dataRefreshRunning = true;
  syncHeader();
  app.innerHTML = '<section class="card"><p class="muted">Daten-Refresh läuft … XTTV, RC-Index, RC-Historie, Analyse-Cache. Bitte warten.</p></section>';
  try {
    const data = await fetchRefreshApi(true);
    state.dataRefreshRunning = false;
    syncHeader();
    renderRefreshReport(app, data, {
      onBack: () => {
        if (data.restart_scheduled) {
          window.location.href = '/';
          return;
        }
        render();
      },
    });
  } catch (error) {
    state.dataRefreshRunning = false;
    syncHeader();
    if (String(error?.message || '').includes('Failed to fetch') || error?.name === 'TypeError') {
      renderRefreshReport(app, {
        ok: false,
        error: 'Refresh läuft bzw. Server wurde neu gestartet. Bitte in ein paar Sekunden erneut zur Hauptseite wechseln.',
      }, {
        onBack: () => { window.location.href = '/'; },
      });
      return;
    }
    renderRefreshReport(app, {
      ok: false,
      error: error.message,
    }, {
      onBack: () => {
        render();
      },
    });
  }
}

async function onLeagueChange(leagueId) {
  state.league = leagueId;
  storeLeague(state.league);
  clearResult();
  state.teams = [];
  state.ownTeam = '';
  state.opponentTeam = '';
  state.loadingPlayers = true;
  syncHeader();
  render();
  try {
    await loadTeams();
    state.ownTeam = pickOwnTeam(state.teams);
    state.opponentTeam = pickOpponentTeam(state.teams, state.ownTeam);
  } catch (error) {
    state.loadingPlayers = false;
    state.loadError = loadErrorText(error);
    syncHeader();
    render();
    return;
  }
  await loadTeamPlayers();
  render();
}

function clearResult() {
  clearTimeout(editAnalysisTimer);
  editAnalysisTimer = null;
  state.result = null;
  state.optimalResult = null;
  state.editMode = false;
}

function loadErrorText(error) {
  return error.message === '__timeout__' ? 'Zeitüberschreitung — der Server antwortet gerade nicht.' : error.message;
}

function loadErrorHtml() {
  if (!state.loadError) return '';
  return `<div class="empty warning-box" role="alert"><strong>Laden fehlgeschlagen</strong><br>${escapeHtml(state.loadError)}<br><button type="button" class="secondary" data-action="reload-league">Erneut laden</button></div>`;
}

async function init() {
  applyAdminTokenFromUrl();
  app.innerHTML = '<section class="card"><p class="muted">Lade Daten …</p></section>';
  try {
    const health = await fetch('/api/db/health').then((r) => r.json()).catch(() => ({ ok: false, error: 'Backend nicht erreichbar' }));
    if (!health.ok) {
      app.innerHTML = `<section class="card"><h2>Datenbank nicht erreichbar</h2><p>${escapeHtml(health.error || 'PostgreSQL antwortet nicht.')}</p><p class="muted">Starte Postgres und danach <code>.\\scripts\\start-dev.ps1</code>.</p></section>`;
      return;
    }

    state.adminRequired = await fetchAdminRequired();

    const leagueData = await api('/api/leagues');
    state.leagues = leagueData.leagues || [];
    const stored = readStoredLeague();
    state.league = state.leagues.some((l) => l.id === stored) ? stored : (state.leagues.find((l) => l.id === DEFAULT_LEAGUE)?.id || state.leagues[0]?.id || DEFAULT_LEAGUE);
    storeLeague(state.league);
    syncHeader();

    await loadTeams();
    state.ownTeam = pickOwnTeam(state.teams);
    state.opponentTeam = pickOpponentTeam(state.teams, state.ownTeam);
    await loadTeamPlayers();
    render();
  } catch (e) {
    app.innerHTML = `<section class="card"><h2>Fehler</h2><p>${escapeHtml(loadErrorText(e))}</p><p class="muted">Prüfe ob der Server läuft: <code>.\\scripts\\start-dev.ps1</code></p></section>`;
  }
}

async function loadTeams() {
  const q = state.league ? `?league=${encodeURIComponent(state.league)}` : '';
  const d = await api(`/api/teams${q}`);
  state.teams = d.teams || [];
}

async function loadTeamPlayers() {
  const loadId = ++teamLoadId;
  state.loadingPlayers = true;
  state.loadError = '';
  syncHeader();
  const leagueQ = state.league ? '&league=' + encodeURIComponent(state.league) : '';
  try {
    if (!state.ownTeam) {
      state.ownPlayers = [];
      state.opponentPlayers = [];
      state.selectedOwn = [];
      state.selectedOpp = [];
      state.opponentDirection = '';
      state.doublePair1Ids = [];
      state.doublesSuggestion = null;
      state.result = null;
      state.optimalResult = null;
      state.editMode = false;
      return;
    }
    const ownPromise = api('/api/teams/players?team=' + encodeURIComponent(state.ownTeam) + leagueQ);
    const oppPromise = state.opponentTeam
      ? api('/api/teams/players?team=' + encodeURIComponent(state.opponentTeam) + leagueQ)
      : Promise.resolve({ players: [] });
    const [own, opp] = await Promise.all([ownPromise, oppPromise]);
    if (loadId !== teamLoadId) return;
    state.ownPlayers = own.players;
    state.opponentPlayers = opp.players;
    state.selectedOwn = [];
    state.selectedOpp = [];
    state.opponentDirection = '';
    state.doublePair1Ids = [];
    state.doublesSuggestion = null;
    state.result = null;
    state.optimalResult = null;
    state.editMode = false;
  } catch (error) {
    if (loadId !== teamLoadId) return;
    // Never keep the previous team's players under the new team's name.
    state.ownPlayers = [];
    state.opponentPlayers = [];
    state.selectedOwn = [];
    state.selectedOpp = [];
    state.loadError = loadErrorText(error);
  } finally {
    if (loadId === teamLoadId) {
      state.loadingPlayers = false;
      syncHeader();
    }
  }
}

function defaultDoublePair1Ids(selectedIds) {
  return [...selectedIds].map(String).slice(0, 2);
}

function ensureDoublePairs() {
  if (state.selectedOwn.length !== 4) {
    state.doublePair1Ids = [];
    return;
  }
  const selected = state.selectedOwn.map(String);
  const valid = state.doublePair1Ids.length === 2 && state.doublePair1Ids.every((id) => selected.includes(id));
  if (!valid) {
    if (state.doublesSuggestion?.suggested_pair_a?.length === 2) {
      state.doublePair1Ids = state.doublesSuggestion.suggested_pair_a.map(String);
    } else {
      state.doublePair1Ids = defaultDoublePair1Ids(selected);
    }
  }
}

/** Ask once per selection; a late answer for another selection is ignored. */
async function scheduleDoublesSuggestion() {
  if (state.selectedOwn.length !== 4) {
    doublesSuggestionKey = '';
    return;
  }
  if (state.loadingPlayers) return;
  const ids = state.selectedOwn.map(String);
  const key = `${state.league}|${state.ownTeam}|${[...ids].sort().join(',')}`;
  if (key === doublesSuggestionKey) return;
  doublesSuggestionKey = key;
  const pairsBefore = state.doublePair1Ids.join(',');
  const leagueQ = state.league ? `&league=${encodeURIComponent(state.league)}` : '';
  try {
    const suggestion = await api(`/api/doubles/suggest?player_ids=${encodeURIComponent(ids.join(','))}&team=${encodeURIComponent(state.ownTeam)}${leagueQ}`);
    if (key !== doublesSuggestionKey) return;
    state.doublesSuggestion = suggestion;
    // Pairs the user already changed, or a result already shown, stay as they are.
    if (state.doublePair1Ids.join(',') !== pairsBefore || state.result || state.analysisLoading) return;
    state.doublePair1Ids = (suggestion.suggested_pair_a || []).map(String);
    state.strongerDoublePair = suggestion.suggested_stronger_pair === 2 ? 2 : 1;
    render();
  } catch {
    /* the pairs stay editable by hand */
  }
}

function toggleDoublePair(playerId) {
  ensureDoublePairs();
  const p1 = [...state.doublePair1Ids];
  const p2 = state.selectedOwn.filter((id) => !p1.includes(String(id)));
  const id = String(playerId);
  if (p1.includes(id)) {
    state.doublePair1Ids = p1.filter((x) => x !== id).concat(String(p2[0]));
  } else {
    state.doublePair1Ids = p1.filter((x) => x !== String(p1[0])).concat(id);
  }
  state.result = null;
  state.optimalResult = null;
  state.editMode = false;
  render();
}

function doublesSetupHtml() {
  if (state.selectedOwn.length !== 4) return '';
  ensureDoublePairs();
  const p1 = state.doublePair1Ids;
  const p2 = state.selectedOwn.filter((id) => !p1.includes(String(id)));
  const chip = (id) => `<button type="button" class="double-chip-compact" data-double-toggle="${escapeHtml(id)}" ${state.analysisLoading ? 'disabled' : ''}>${escapeHtml(displaySurname(ownNameById(id)))}</button>`;
  return `<div class="doubles-setup-compact"><div class="doubles-setup-head"><span class="doubles-setup-label">Doppel</span><span class="doubles-strong-inline"><span class="muted">Stärker</span><label class="doubles-strong-opt"><input type="radio" name="strongerDoublePair" value="1" ${state.strongerDoublePair === 1 ? 'checked' : ''} ${state.analysisLoading ? 'disabled' : ''}><span>1</span></label><label class="doubles-strong-opt"><input type="radio" name="strongerDoublePair" value="2" ${state.strongerDoublePair === 2 ? 'checked' : ''} ${state.analysisLoading ? 'disabled' : ''}><span>2</span></label></span></div><div class="doubles-compact-pairs"><div class="doubles-compact-pair"><span class="pair-tag">1</span><div class="double-chips-compact">${p1.map((id) => chip(id)).join('')}</div></div><div class="doubles-compact-pair"><span class="pair-tag">2</span><div class="double-chips-compact">${p2.map((id) => chip(id)).join('')}</div></div></div><p class="muted doubles-setup-hint">Tippen zum Tauschen zwischen den Paaren</p></div>`;
}

/** XTTV names are usually „Nachname Vorname“ — first token is the surname. */
function displaySurname(full) {
  const parts = String(full || '').trim().split(/\s+/).filter(Boolean);
  return parts[0] || '';
}

function pairNames(players, nameFn) {
  return (players || []).map((p) => escapeHtml(nameFn(p.id) || displaySurname(p.name) || `Spieler ${p.id}`)).join(' / ');
}

function buildOwnDoublesFromSetup() {
  if (state.selectedOwn.length !== 4) return null;
  ensureDoublePairs();
  const p1 = state.doublePair1Ids.map(String);
  const p2 = state.selectedOwn.map(String).filter((id) => !p1.includes(id));
  if (p1.length !== 2 || p2.length !== 2) return null;
  const placement = state.result?.recommendation?.recommended_doubles_on
    ?? state.result?.doubles_advice?.stronger_on_recommended
    ?? 5;
  const strong = state.strongerDoublePair === 2 ? p2 : p1;
  const weak = state.strongerDoublePair === 2 ? p1 : p2;
  const g5 = placement === 10 ? weak : strong;
  const g10 = placement === 10 ? strong : weak;
  const mk = (ids) => ({ players: ids.map((id) => ({ id, name: ownNameById(id) })) });
  return { game5: mk(g5), game10: mk(g10) };
}

function resolveOwnDoubles() {
  const rec = state.result?.recommendation?.doubles;
  if (rec?.game5?.players?.length && rec?.game10?.players?.length) return rec;
  const advice = state.result?.doubles_advice;
  if (advice?.game5?.players?.length && advice?.game10?.players?.length) return advice;
  return buildOwnDoublesFromSetup();
}

function doublesPlayerRows(doubles, nameFn) {
  if (!doubles?.game5?.players?.length || !doubles?.game10?.players?.length) return '';
  const row = (badge, game) => `<div class="optimal-player"><span>${badge}</span><strong>${pairNames(game.players, nameFn)}</strong></div>`;
  return `<div class="doubles-lineup" style="display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:8px">${row('5', doubles.game5)}${row('10', doubles.game10)}</div>`;
}

function ownSurnameById(id) {
  return displaySurname(ownNameById(id));
}

function opponentSurnameById(id) {
  return displaySurname(opponentNameById(id));
}

function ownDoublesLineupHtml() {
  return doublesPlayerRows(resolveOwnDoubles(), ownSurnameById);
}

function setupPanelHtml(own, opp, opponents) {
  const analyzeDisabled = !canAnalyze();
  const analyzeLabel = state.analysisLoading ? 'Berechnung läuft …' : 'Optimale Aufstellung berechnen';
  const oppComplete = state.selectedOpp.length === 4;
  const oppHint = state.selectedOpp.length === 0 && !state.loadingPlayers
    ? '<p class="muted setup-opp-hint">Optional — ohne Auswahl nutzt die Berechnung typische Aufstellungen aus der Gegner-Historie.</p>'
    : '';
  const phaseBlock = `<div class="phase-primary-block${oppComplete ? ' complete' : ''}"><h2 class="setup-heading">Bekannte Gegner <span class="selection-count">${state.selectedOpp.length}/4</span></h2>${oppHint}${state.loadingPlayers ? '<div class="empty">Spieler werden geladen …</div>' : players(opp, state.selectedOpp, 'opp')}${opponentDirectionHtml()}</div>`;
  return `${loadErrorHtml()}<div class="setup-teams-block"><div class="setup-team-row">${select('Eigene Mannschaft', 'ownTeam', state.teams)}${venueSelect()}</div>${select('Gegner', 'opponentTeam', opponents)}</div><h2 class="setup-heading">Eigene Spieler <span class="selection-count">${state.selectedOwn.length}/4</span></h2>${state.loadingPlayers ? '<div class="empty">Spieler werden geladen …</div>' : players(own, state.selectedOwn, 'own')}${doublesSetupHtml()}${phaseBlock}<details class="collapsible setup-advanced"><summary><span class="collapsible-title">Erweitert (Beta)</span></summary><div class="collapsible-body"><label class="option-check"><input type="checkbox" data-field="useSpieltyp" ${state.useSpieltyp ? 'checked' : ''} ${state.loadingPlayers || state.analysisLoading ? 'disabled' : ''}><span>Spielertyp inkludieren</span></label><p class="muted option-hint">Offensiv/Noppen/Defensiv/Normal</p></div></details><button class="primary setup-analyze" data-action="analyze" ${analyzeDisabled ? 'disabled' : ''}>${analyzeLabel}</button>`;
}

function opponentDirectionHtml() {
  if (state.selectedOpp.length !== 4) return '';
  return `<div class="direction-select"><span class="direction-label">Gegnerische Aufstellungsrichtung</span><div class="direction-options"><label class="direction-option ${state.opponentDirection === 'letters' ? 'selected' : ''}"><input type="radio" name="opponentDirection" data-direction="letters" ${state.opponentDirection === 'letters' ? 'checked' : ''} ${state.analysisLoading ? 'disabled' : ''}><span>A–D waagrecht</span></label><label class="direction-option ${state.opponentDirection === 'numbers' ? 'selected' : ''}"><input type="radio" name="opponentDirection" data-direction="numbers" ${state.opponentDirection === 'numbers' ? 'checked' : ''} ${state.analysisLoading ? 'disabled' : ''}><span>1–4 senkrecht</span></label></div></div>`;
}

function venueSelect() {
  return `<label class="venue-label">Ort<select data-field="ownIsHome" ${state.loadingPlayers || state.analysisLoading ? 'disabled' : ''}><option value="home" ${state.ownIsHome ? 'selected' : ''}>Heim</option><option value="away" ${!state.ownIsHome ? 'selected' : ''}>Gast</option></select></label>`;
}

function shouldShowResultPanel() {
  if (state.analysisLoading) return true;
  if (state.result?.recommendation) return true;
  if (state.result && (state.result.message || state.result.error || (state.result.warnings || []).length)) {
    return true;
  }
  return false;
}

function resultPanelHtml(resultTitle) {
  if (!shouldShowResultPanel()) return '';
  const disabled = state.analysisLoading ? 'disabled' : '';
  let editActions = '';
  if (state.result?.recommendation && !state.result.is_fallback) {
    if (state.editMode) {
      editActions = `<button type="button" class="secondary edit-button" data-action="reset-edit" ${disabled}>Zurück</button>`;
    } else {
      editActions = `<button type="button" class="secondary edit-button" data-action="toggle-edit" ${disabled}>Anpassen</button>`;
    }
  }
  return `<div class="card highlight result-card" id="result-panel"><div class="result-card-heading"><h2 class="section-title">${resultTitle}</h2>${editActions}</div>${resultHtml()}</div>`;
}

function render() {
  keepFocus(app, renderPage);
}

function renderPage() {
  const own = state.ownPlayers;
  const opp = state.opponentPlayers;
  const opponents = state.teams.filter((t) => t.id !== state.ownTeam);
  const resultTitle = isPhaseThreeReady() ? 'Optimale Aufstellung' : 'Empfehlung';
  app.innerHTML = `<section class="grid two lineup-layout"><div class="card setup-card">${setupPanelHtml(own, opp, opponents)}</div>${resultPanelHtml(resultTitle)}</section>`;
  bind();
  scheduleDoublesSuggestion();
}

function select(label, field, items) {
  const current = state[field];
  const placeholder = `<option value="" ${!current ? 'selected' : ''}>— wählen —</option>`;
  const options = items.map(
    (x) => `<option value="${escapeHtml(x.id)}" ${current === x.id ? 'selected' : ''}>${escapeHtml(x.name)}</option>`,
  ).join('');
  return `<label>${label}<select data-field="${field}" ${state.loadingPlayers || state.analysisLoading ? 'disabled' : ''}>${placeholder}${options}</select></label>`;
}

function rcLabel(p) {
  if (!p.rc_matched) return 'unmatched';
  if (p.rc_rating == null || Number.isNaN(Number(p.rc_rating))) return 'unmatched';
  const rating = Math.round(Number(p.rc_rating));
  if (p.rc_deviation != null && !Number.isNaN(Number(p.rc_deviation))) {
    return `${rating} ± ${Math.round(Number(p.rc_deviation))}`;
  }
  return String(rating);
}

function players(list, selected, group) {
  const sorted = [...(list || [])].sort((a, b) => {
    const aRating = Number(a.rc_rating);
    const bRating = Number(b.rc_rating);
    const aHasRating = a.rc_rating != null && Number.isFinite(aRating);
    const bHasRating = b.rc_rating != null && Number.isFinite(bRating);
    if (aHasRating !== bHasRating) return aHasRating ? -1 : 1;
    if (aHasRating && aRating !== bRating) return bRating - aRating;
    return String(a.name || '').localeCompare(String(b.name || ''), 'de');
  });
  return `<div class="players">${sorted.map((p) => {
    const label = rcLabel(p);
    const small = label === 'unmatched' ? 'unmatched' : `RC ${label}`;
    const showReserve = group === 'own' && p.is_reserve;
    const reserveHint = showReserve ? ' · Ersatz' : '';
    return `<button class="player ${selected.includes(p.id) ? 'selected' : ''}${showReserve ? ' player-club-extra' : ''}" data-player="${p.id}" data-group="${group}" aria-pressed="${selected.includes(p.id)}" ${state.analysisLoading ? 'disabled' : ''}><span><strong>${escapeHtml(p.name)}</strong></span><small>${escapeHtml(small)}${escapeHtml(reserveHint)}</small></button>`;
  }).join('')}</div>`;
}

function ownNameById(id) {
  const p = state.ownPlayers.find((x) => String(x.id) === String(id));
  return p?.name || `Spieler ${id}`;
}

function opponentNameById(id) {
  const p = state.opponentPlayers.find((x) => String(x.id) === String(id));
  return p?.name || `Spieler ${id}`;
}

function ownLineup(ids, backendNames) {
  const labels = state.opponentDirection === 'numbers' ? ['A', 'B', 'C', 'D'] : ['1', '2', '3', '4'];
  return (ids || []).map((id, i) => `<div class="optimal-player"><span>${labels[i] || i + 1}</span><strong>${escapeHtml(ownNameById(id) || backendNames?.[i] || `Spieler ${id}`)}</strong></div>`).join('');
}

function moveButtonHtml(id, index, direction) {
  const up = direction === 'up';
  const disabled = state.analysisLoading || (up ? index === 0 : index === state.editOwnOrder.length - 1);
  return `<button type="button" class="edit-move" data-move-player="${escapeHtml(id)}" data-move-direction="${direction}" aria-label="${escapeHtml(ownNameById(id))} nach ${up ? 'oben' : 'unten'}" ${disabled ? 'disabled' : ''}>${up ? '↑' : '↓'}</button>`;
}

function editableLineupHtml() {
  const ids = state.editOwnOrder;
  const labels = state.opponentDirection === 'numbers' ? ['A', 'B', 'C', 'D'] : ['1', '2', '3', '4'];
  return `<div class="optimal-players editable-lineup">${ids.map((id, i) => `<div class="optimal-player edit-player" draggable="${state.analysisLoading ? 'false' : 'true'}" data-edit-player="${escapeHtml(id)}" data-edit-index="${i}"><span>${labels[i]}</span><strong>${escapeHtml(ownNameById(id))}</strong>${moveButtonHtml(id, i, 'up')}${moveButtonHtml(id, i, 'down')}</div>`).join('')}</div><div class="edit-hint muted">Spieler ziehen oder Pfeile antippen – Siegchance und Details aktualisieren sich automatisch.</div>`;
}

function editableDoublesHtml() {
  const doubles = state.editDoubles;
  if (!doubles?.game5 || !doubles?.game10) return '';
  const row = (game, ids) => `<div class="optimal-player edit-double" draggable="${state.analysisLoading ? 'false' : 'true'}" data-edit-double="${game}"><span>${game}</span><strong>${ids.map((id) => escapeHtml(ownNameById(id))).join(' / ')}</strong></div>`;
  return `<div class="doubles-lineup editable-doubles">${row('5', doubles.game5)}${row('10', doubles.game10)}</div><button type="button" class="secondary edit-swap" data-action="swap-doubles" ${state.analysisLoading ? 'disabled' : ''}>Doppel tauschen</button>`;
}

function opponentLineup(pred, { includeDoubles = true } = {}) {
  const singles = (pred?.players || []).map((p, i) => {
    const id = typeof p === 'object' ? p.id : p;
    const name = typeof p === 'object' ? p.name : null;
    return `<div class="optimal-player"><span>${i + 1}</span><strong>${escapeHtml(opponentNameById(id) || name || `Spieler ${id}`)}</strong></div>`;
  }).join('');
  const doubles = includeDoubles ? doublesPlayerRows(pred?.doubles, opponentSurnameById) : '';
  return singles + doubles;
}

function collapsible(id, title, bodyHtml, hint = '') {
  const open = state.uiExpanded[id];
  const hintHtml = hint ? `<span class="collapsible-hint">${escapeHtml(hint)}</span>` : '';
  return `<details class="collapsible" data-collapse="${id}" ${open ? 'open' : ''}><summary><span class="collapsible-title">${escapeHtml(title)}</span>${hintHtml}</summary><div class="collapsible-body">${bodyHtml}</div></details>`;
}

function explanationBody(explanation) {
  if (!explanation) return '<p class="muted">Keine Erklärung verfügbar.</p>';
  return `<p class="why-headline">${escapeHtml(explanation.headline || 'Die Aufstellung erzielt im Modell die höchste Siegchance.')}</p><ul class="why-list">${(explanation.bullets || []).map((x) => `<li>${escapeHtml(x)}</li>`).join('')}</ul><div class="why-note">Modellbegründung, keine Garantie für den tatsächlichen Spielausgang.</div>`;
}

function formatInfoPct(value) {
  const n = Number(value);
  if (!Number.isFinite(n)) return '—';
  return `${(n * 100).toFixed(0).replace('.', ',')} %`;
}

function playerInfoCardHtml(p) {
  const expectedLabel = p.expected_singles_wins != null
    ? `${p.expected_singles_wins} erwartete Einzel`
    : '— erwartete Einzel';
  const rawHint = p.expected_singles_wins_raw != null && p.expected_singles_wins_raw !== p.expected_singles_wins
    ? ` (Ø ${String(p.expected_singles_wins_raw).replace('.', ',')})`
    : '';
  const summaryBits = [];
  if (p.lineup_position) summaryBits.push(`Pos ${p.lineup_position}`);
  summaryBits.push(`${expectedLabel}${rawHint}`);
  const summaryLine = summaryBits.join(' · ');

  const matchupLines = (p.expected_singles_matchups || []).map((m) => {
    const opp = m.opponent_display || m.opponent_name || '—';
    return `<li class="info-matchup-row"><span class="info-matchup-game">Sp. ${m.game_number}</span><span class="info-matchup-opp">vs ${escapeHtml(opp)}</span><strong class="info-matchup-win">${formatInfoPct(m.win_probability)} Sieg</strong></li>`;
  }).join('');

  const matchups = matchupLines ? `<ul class="info-matchup-compact-list">${matchupLines}</ul>` : '';

  return `<div class="info-player-card"><div class="info-player-head"><strong>${escapeHtml(p.player_name)}</strong><span class="info-player-summary">${escapeHtml(summaryLine)}</span></div>${matchups}</div>`;
}

function infoSummaryHtml(summary) {
  if (!summary) return '<p class="muted">Keine Zusatzinfos verfügbar.</p>';
  const metaRows = [];
  if (summary.own_rc_sum != null && summary.opponent_top_lineup_rc_sum != null) {
    const ownCount = summary.own_rc_count != null && summary.own_rc_count < 4 ? ` (${summary.own_rc_count}/4)` : '';
    const oppCount = summary.opponent_rc_count != null && summary.opponent_rc_count < 4 ? ` (${summary.opponent_rc_count}/4)` : '';
    metaRows.push([
      'Spielstärke RC-Summen',
      `${Math.round(Number(summary.own_rc_sum))}${ownCount} gegen ${Math.round(Number(summary.opponent_top_lineup_rc_sum))}${oppCount}`,
    ]);
  }
  if (summary.expected_first_doubles_probability != null) {
    metaRows.push(['Doppel-Siegchancen', `Doppel 1: ${pct(summary.expected_first_doubles_probability)} · Doppel 2: ${pct(summary.expected_second_doubles_probability)}`]);
  }
  if (summary.top_lineup_margin_pp != null && summary.top_lineup_margin_pp >= 0.5) {
    metaRows.push(['Abstand zur 2. Aufstellung', `${summary.top_lineup_margin_pp.toFixed(1).replace('.', ',')} PP`]);
  }
  if (summary.h2h_pairs_with_data != null) {
    metaRows.push(['Direkte Duelle', `Anzahl: ${summary.h2h_pairs_with_data}`]);
  }

  const playerCards = (summary.own_players || []).map((p) => playerInfoCardHtml(p)).join('');

  return `<div class="info-meta-grid">${metaRows.map(([label, value]) => `<div class="info-meta-row"><span>${escapeHtml(label)}</span><strong>${escapeHtml(value)}</strong></div>`).join('')}</div><div class="info-player-cards">${playerCards}</div>`;
}

/** Relative difference in win chance: 60 % instead of 50 % = 20 % higher. */
function relativePercent(win, reference) {
  const value = (Number(win) / Number(reference) - 1) * 100;
  return Number(reference) > 0 && Number.isFinite(value) ? value : null;
}

function formatRelative(value) {
  const amount = Math.abs(value);
  return `${amount.toFixed(amount > 0 && amount < 0.05 ? 2 : 1).replace('.', ',')} %`;
}

function altLineupsHtml(recommendations) {
  const items = (recommendations || []).slice(1, 6);
  if (!items.length) return '<p class="muted">Keine weiteren Aufstellungen.</p>';
  return `<ol class="prediction-list">${items.map((x) => {
    const best = Number(recommendations[0].team_win_probability);
    const loss = relativePercent(best - Number(x.loss_pp_vs_optimal) / 100, best);
    const lossText = loss == null ? '' : `-${formatRelative(loss)}`;
    return `<li><div class="recommendation-rank">#${x.rank}</div><div class="recommendation-names">${ownLineup(x.own_player_ids, x.players)}</div><strong class="alt-lineup-loss">${lossText}</strong></li>`;
  }).join('')}</ol>`;
}

function opponentLineupsHtml(predictions, skipFirst = true) {
  const items = skipFirst ? (predictions || []).slice(1) : (predictions || []);
  if (!items.length) return '<p class="muted">Keine weiteren Gegner-Aufstellungen im Modell.</p>';
  return `<ol class="prediction-list opponent-lineup-list">${items.map((p, i) => `<li><div class="recommendation-rank">#${skipFirst ? i + 2 : i + 1}</div><div class="recommendation-names">${opponentLineup(p)}</div><strong>${pct(p.probability)}</strong></li>`).join('')}</ol>`;
}

function explanationHtml(explanation) {
  if (!explanation) return '';
  return collapsible('why', 'Warum diese Aufstellung?', explanationBody(explanation), 'Modellbegründung');
}

function resultHtml() {
  if (state.analysisLoading && !state.result?.recommendation) {
    return analysisLoadingHtml();
  }
  if (!state.result) {
    return '';
  }
  if (!state.result.recommendation) {
    const fallback = clientStrengthFallbackResult();
    if (fallback?.recommendation) {
      state.result = { ...fallback, warnings: [...fallback.warnings, ...(state.result.warnings || [])] };
    } else {
      const warning = (state.result.warnings || []).join(' | ');
      return `<div class="empty warning-box"><strong>Hinweis</strong><br>${escapeHtml(warning || state.result.message || 'Bitte erneut berechnen.')}</div>`;
    }
  }
  const loadingOverlay = state.analysisLoading ? `<div class="result-updating">${analysisLoadingHtml(true)}</div>` : '';
  const b = state.result.recommendation;
  const opp = state.result.most_likely_opponent;
  const summary = state.result.info_summary;
  const rcHint = summary?.own_rc_sum != null && summary?.opponent_top_lineup_rc_sum != null
    ? 'Spielstärkevergleich'
    : 'Modelldetails';

  const alternatives = (state.result.recommendations?.length || 1) > 1
    ? collapsible('altLineups', 'Alternative Aufstellungen', altLineupsHtml(state.result.recommendations), `${Math.min(5, state.result.recommendations.length - 1)} weitere`)
    : '';
  const dataWarnings = (state.result.warnings || []).filter((warning) => {
    if (!warning) return false;
    return !/Analyse mit reduziertem Detail abgeschlossen/i.test(String(warning));
  });
  const warningBanner = dataWarnings.length
    ? `<div class="empty warning-box" style="margin-bottom:12px"><strong>Hinweis zur Datenqualität</strong><br>${dataWarnings.map((w) => escapeHtml(w)).join('<br>')}</div>`
    : '';
  if (state.result.is_fallback) {
    return `${loadingOverlay}<div class="optimal-result${state.analysisLoading ? ' is-updating' : ''}">${warningBanner}<div class="optimal-label">Reihenfolge nach RC-Stärke</div><div class="optimal-players">${ownLineup(b.own_player_ids, b.players)}</div></div>`;
  }
  const lineupHtml = state.editMode ? `${editableLineupHtml()}${editableDoublesHtml()}` : `<div class="optimal-players">${ownLineup(b.own_player_ids, b.players)}${ownDoublesLineupHtml()}</div>`;
  const comparison = state.editMode && state.result?.optimal_recommendation && state.optimalResult?.recommendation ? `<div class="edit-comparison">Optimal: ${pct(state.optimalResult.recommendation.team_win_probability)} · <span class="edit-deviation">${formatRelative(Math.min(0, relativePercent(b.team_win_probability, state.optimalResult.recommendation.team_win_probability) ?? 0))} niedrigere Siegchance als optimal</span></div><button type="button" class="secondary reset-edit-button" data-action="reset-edit" ${state.analysisLoading ? 'disabled' : ''}>Zurück zur optimalen Aufstellung</button>` : '';
  const resultClass = state.editMode ? 'fixed editing' : (state.result?.optimal_recommendation ? 'fixed' : '');
  const staleClass = state.analysisLoading ? ' is-updating' : '';
  return `${loadingOverlay}<div class="optimal-result ${resultClass}${staleClass}">${warningBanner}<div class="optimal-label">${state.editMode ? 'Angepasste Aufstellung' : 'Empfohlene Aufstellung'}</div>${lineupHtml}${resultMetricsHtml(b)}${lineupMetricsHtml(b, state.optimalResult?.recommendation || b)}<div class="probability-breakdown"><span>Unentschieden ${pct(b.team_draw_probability)}</span><span>Niederlage ${pct(b.team_loss_probability)}</span></div>${comparison}</div>${!state.editMode ? explanationHtml(state.result.explanation) : ''}${!state.editMode ? collapsible('moreInfo', 'Mehr Info', infoSummaryHtml(summary), rcHint) : ''}${opp && !isPhaseThreeReady() ? `<div class="opponent-prediction"><div class="optimal-label">Wahrscheinlichste gegnerische Aufstellung</div><div class="muted small-text">${pct(opp.probability)} Wahrscheinlichkeit</div><div class="optimal-players">${opponentLineup(opp)}</div></div>` : ''}${alternatives}`;
}

function analysisLoadingHtml(compact = false) {
  const klass = compact ? 'analysis-loading compact' : 'analysis-loading';
  return `<div class="${klass}" role="status" aria-live="polite"><div class="loading-title">Berechnung läuft …</div><div class="loading-track"><div class="loading-bar"></div></div>${compact ? '' : '<div class="loading-text">Spielstärken, direkte Duelle und Gegner-Aufstellungen werden berücksichtigt.</div>'}</div>`;
}

function pct(v) {
  return `${(Number(v) * 100).toFixed(1).replace('.', ',')} %`;
}

function formatFromExpectedWins(win, own, opp, loss = 0, draw = 0) {
  const favorUs = win > loss && win > draw && own >= opp;
  const favorThem = loss > win && loss > draw && opp >= own;
  if (own >= 7.5 || (win > 0.55 && own >= opp) || favorUs) {
    const oppR = Math.round(opp);
    if (oppR <= 0 && opp < 0.5) return '10:0';
    if (oppR <= 1 && opp < 1.5) return '9:1';
    return `8:${Math.max(2, Math.min(6, oppR))}`;
  }
  if (opp >= 7.5 || (win < 0.45 && opp >= own) || favorThem) {
    const ownR = Math.round(own);
    if (ownR >= 2) return `${Math.max(2, Math.min(7, ownR))}:8`;
    if (ownR <= 0 && own < 0.5) return '0:10';
    if (ownR <= 1 && own < 1.5) return '1:9';
    return `${Math.max(2, Math.min(6, ownR))}:8`;
  }
  return '7:7';
}

function formatMatchScoreDisplay(recommendation) {
  const win = Number(recommendation?.team_win_probability ?? 0);
  const loss = Number(recommendation?.team_loss_probability ?? 0);
  const draw = Number(recommendation?.team_draw_probability ?? 0);
  const own = Number(recommendation?.expected_own_wins);
  const opp = Number(recommendation?.expected_opponent_wins);
  if (Number.isFinite(own) && Number.isFinite(opp)) {
    return formatFromExpectedWins(win, own, opp, loss, draw);
  }
  if (recommendation?.expected_score_display) return recommendation.expected_score_display;
  return formatFromExpectedWins(win, 0, 0);
}

function scoreText(recommendation) {
  return formatMatchScoreDisplay(recommendation);
}

function scheduleEditAnalysis() {
  if (!state.editMode || !canAnalyze()) return;
  clearTimeout(editAnalysisTimer);
  editAnalysisTimer = setTimeout(() => {
    editAnalysisTimer = null;
    if (state.editMode && canAnalyze()) runAnalysis();
  }, 400);
}

function reorderEditOwnOrder(from, to) {
  if (!Number.isInteger(from) || !Number.isInteger(to) || from === to) return;
  const next = [...state.editOwnOrder];
  const [moved] = next.splice(from, 1);
  next.splice(to, 0, moved);
  state.editOwnOrder = next;
  render();
  scheduleEditAnalysis();
}

function swapEditDoubles() {
  if (!state.editDoubles) return;
  const next = { ...state.editDoubles, game5: [...state.editDoubles.game5], game10: [...state.editDoubles.game10] };
  [next.game5, next.game10] = [next.game10, next.game5];
  state.editDoubles = next;
  render();
  scheduleEditAnalysis();
}

function bindEditableLineupControls() {
  app.querySelectorAll('[data-move-player]').forEach((el) => el.addEventListener('click', () => {
    const from = state.editOwnOrder.map(String).indexOf(el.dataset.movePlayer);
    const to = from + (el.dataset.moveDirection === 'up' ? -1 : 1);
    if (from >= 0 && to >= 0 && to < state.editOwnOrder.length) reorderEditOwnOrder(from, to);
  }));
  app.querySelector('[data-action="swap-doubles"]')?.addEventListener('click', swapEditDoubles);
  app.querySelectorAll('[data-edit-player]').forEach((el) => {
    el.addEventListener('dragstart', (e) => {
      if (state.analysisLoading) return;
      e.dataTransfer.effectAllowed = 'move';
      e.dataTransfer.setData('text/plain', el.dataset.editIndex);
    });
    el.addEventListener('dragover', (e) => e.preventDefault());
    el.addEventListener('drop', (e) => {
      e.preventDefault();
      reorderEditOwnOrder(Number(e.dataTransfer.getData('text/plain')), Number(el.dataset.editIndex));
    });

    let touchFrom = null;
    el.addEventListener('touchstart', (e) => {
      if (state.analysisLoading) return;
      touchFrom = Number(el.dataset.editIndex);
      el.classList.add('edit-touch-active');
    }, { passive: true });
    el.addEventListener('touchmove', (e) => {
      if (touchFrom === null) return;
      const touch = e.touches[0];
      const hit = document.elementFromPoint(touch.clientX, touch.clientY);
      app.querySelectorAll('[data-edit-player].edit-touch-target').forEach((node) => node.classList.remove('edit-touch-target'));
      hit?.closest('[data-edit-player]')?.classList.add('edit-touch-target');
    }, { passive: true });
    el.addEventListener('touchend', (e) => {
      if (touchFrom === null) return;
      const touch = e.changedTouches[0];
      const hit = document.elementFromPoint(touch.clientX, touch.clientY);
      const target = hit?.closest('[data-edit-player]');
      app.querySelectorAll('[data-edit-player].edit-touch-active, [data-edit-player].edit-touch-target').forEach((node) => {
        node.classList.remove('edit-touch-active', 'edit-touch-target');
      });
      if (target) {
        reorderEditOwnOrder(touchFrom, Number(target.dataset.editIndex));
      }
      touchFrom = null;
    });
    el.addEventListener('touchcancel', () => {
      touchFrom = null;
      el.classList.remove('edit-touch-active', 'edit-touch-target');
    });
  });

  app.querySelectorAll('[data-edit-double]').forEach((el) => {
    el.addEventListener('dragstart', (e) => {
      if (state.analysisLoading) return;
      e.dataTransfer.effectAllowed = 'move';
      e.dataTransfer.setData('text/plain', el.dataset.editDouble);
    });
    el.addEventListener('dragover', (e) => e.preventDefault());
    el.addEventListener('drop', (e) => {
      e.preventDefault();
      const from = e.dataTransfer.getData('text/plain');
      const to = el.dataset.editDouble;
      if (!state.editDoubles || from === to) return;
      swapEditDoubles();
    });

    // HTML5 drag/drop is not available reliably on touch devices. Keep the
    // same drag interaction as the singles editor and swap only on release
    // over the other doubles row.
    let touchFrom = null;
    el.addEventListener('touchstart', () => {
      if (state.analysisLoading) return;
      touchFrom = el.dataset.editDouble;
      el.classList.add('edit-touch-active');
    }, { passive: true });
    el.addEventListener('touchmove', (e) => {
      if (touchFrom === null) return;
      const touch = e.touches[0];
      const hit = document.elementFromPoint(touch.clientX, touch.clientY);
      app.querySelectorAll('[data-edit-double].edit-touch-target').forEach((node) => node.classList.remove('edit-touch-target'));
      hit?.closest('[data-edit-double]')?.classList.add('edit-touch-target');
    }, { passive: true });
    el.addEventListener('touchend', (e) => {
      if (touchFrom === null) return;
      const touch = e.changedTouches[0];
      const hit = document.elementFromPoint(touch.clientX, touch.clientY);
      const target = hit?.closest('[data-edit-double]');
      app.querySelectorAll('[data-edit-double].edit-touch-active, [data-edit-double].edit-touch-target').forEach((node) => {
        node.classList.remove('edit-touch-active', 'edit-touch-target');
      });
      if (target && target.dataset.editDouble !== touchFrom) swapEditDoubles();
      touchFrom = null;
    });
    el.addEventListener('touchcancel', () => {
      touchFrom = null;
      el.classList.remove('edit-touch-active', 'edit-touch-target');
    });
  });
}

/** Smaller advantages are not shown. */
const MIN_SHOWN_ADVANTAGE_PERCENT = 1;
/** Above this win chance the order hardly matters; a note replaces the advantages. */
const ONE_SIDED_WIN_CHANCE = 0.8;

function lineupMetricLine(win, reference, label) {
  const gain = relativePercent(win, reference);
  if (gain == null || gain < MIN_SHOWN_ADVANTAGE_PERCENT) return '';
  return `<div class="result-lineup-metric"><strong>${formatRelative(gain)} höhere Siegchance</strong> als mit ${escapeHtml(label)}</div>`;
}

/** ``best`` carries the comparison values; in edit mode ``recommendation`` is the edited line-up. */
function lineupMetricsHtml(recommendation, best = recommendation) {
  const win = Number(recommendation?.team_win_probability);
  if (win > ONE_SIDED_WIN_CHANCE) {
    return lineupMetricsBlock('<div class="result-lineup-metric">Bei sehr einseitigen Partien und klaren Ergebnissen macht die Aufstellung wenig Unterschied.</div>');
  }
  const lines = [];
  if (best?.lineup_spread_pp != null) {
    lines.push(lineupMetricLine(win, Number(best.team_win_probability) - best.lineup_spread_pp / 100, 'der schlechtesten Aufstellung'));
  }
  if (recommendation?.advantage_vs_strength_lineup_pp != null) {
    lines.push(lineupMetricLine(win, win - recommendation.advantage_vs_strength_lineup_pp / 100, 'der Reihenfolge nach RC-Stärke'));
  }
  return lineupMetricsBlock(lines.join(''));
}

function lineupMetricsBlock(html) {
  return html ? `<div class="result-lineup-metrics-block"><div class="result-lineup-metrics">${html}</div></div>` : '';
}

function resultMetricsHtml(recommendation) {
  const expectedBlock = recommendation
    ? `<div class="expected-score-block"><div class="expected-score">${escapeHtml(scoreText(recommendation))} <span>Erwartetes Ergebnis</span></div></div>`
    : '';
  return `<div class="result-metrics"><div class="win-probability">${pct(recommendation.team_win_probability)} <span>Siegchance laut Modell</span></div>${expectedBlock}</div>`;
}

function bind() {
  app.querySelectorAll('select').forEach((el) => el.addEventListener('change', async (e) => {
    const field = e.target.dataset.field;
    if (field === 'ownIsHome') {
      state.ownIsHome = e.target.value === 'home';
      state.result = null;
      state.optimalResult = null;
      state.editMode = false;
      render();
      return;
    }
    if (field === 'opponentDirection') {
      state.opponentDirection = e.target.value;
      state.result = null;
      state.optimalResult = null;
      state.editMode = false;
      render();
      return;
    }
    state[field] = e.target.value;
    state.result = null;
    state.optimalResult = null;
    state.editMode = false;
    if (field === 'ownTeam' && state.opponentTeam === state.ownTeam) {
      state.opponentTeam = pickOpponentTeam(state.teams, state.ownTeam);
    }
    const loading = loadTeamPlayers();
    render();
    await loading;
    render();
  }));
  app.querySelectorAll('input[type="checkbox"][data-field]').forEach((el) => el.addEventListener('change', (e) => {
    const field = e.currentTarget.dataset.field;
    if (field === 'useSpieltyp') {
      state.useSpieltyp = e.currentTarget.checked;
      state.result = null;
      state.optimalResult = null;
      state.editMode = false;
      render();
    }
  }));
  app.querySelectorAll('input[type="radio"][data-direction]').forEach((el) => el.addEventListener('change', (e) => {
    if (!e.currentTarget.checked) return;
    state.opponentDirection = e.currentTarget.dataset.direction;
    state.result = null;
    state.optimalResult = null;
    state.editMode = false;
    render();
  }));
  app.querySelectorAll('input[type="radio"][name="strongerDoublePair"]').forEach((el) => el.addEventListener('change', (e) => {
    state.strongerDoublePair = Number(e.target.value) === 2 ? 2 : 1;
    state.result = null;
    state.optimalResult = null;
    state.editMode = false;
    render();
  }));
  app.querySelectorAll('[data-double-toggle]').forEach((el) => el.addEventListener('click', (e) => {
    toggleDoublePair(e.currentTarget.dataset.doubleToggle);
  }));
  app.querySelector('[data-action="toggle-edit"]')?.addEventListener('click', () => {
    const recommendation = state.result?.recommendation;
    if (!recommendation) return;
    state.optimalResult = state.optimalResult || state.result;
    state.editMode = true;
    state.editOwnOrder = [...recommendation.own_player_ids];
    const doubles = recommendation.doubles || state.result.doubles_advice;
    state.editDoubles = doubles?.game5?.players && doubles?.game10?.players
      ? { game5: doubles.game5.players.map((p) => String(p.id)), game10: doubles.game10.players.map((p) => String(p.id)) }
      : null;
    render();
  });
  app.querySelectorAll('[data-action="reset-edit"]').forEach((el) => el.addEventListener('click', () => {
    if (!state.optimalResult || state.analysisLoading) return;
    clearTimeout(editAnalysisTimer);
    editAnalysisTimer = null;
    state.result = state.optimalResult;
    state.editMode = false;
    state.editOwnOrder = [];
    state.editDoubles = null;
    render();
  }));
  bindEditableLineupControls();
  app.querySelector('[data-action="reload-league"]')?.addEventListener('click', () => onLeagueChange(state.league));
  app.querySelectorAll('[data-player]').forEach((el) => el.addEventListener('click', async (e) => {
    const group = e.currentTarget.dataset.group;
    const key = group === 'own' ? 'selectedOwn' : 'selectedOpp';
    const id = e.currentTarget.dataset.player;
    state[key] = state[key].includes(id) ? state[key].filter((x) => x !== id) : state[key].length < 4 ? [...state[key], id] : state[key];
    state.result = null;
    state.optimalResult = null;
    state.editMode = false;
    if (group === 'opp' && state.selectedOpp.length !== 4) state.opponentDirection = '';
    if (group === 'own') {
      state.doublePair1Ids = [];
      state.doublesSuggestion = null;
      doublesSuggestionKey = '';
    }
    render();
  }));
  app.querySelector('[data-action="analyze"]')?.addEventListener('click', () => {
    state.pendingScrollToResult = true;
    runAnalysis();
  });
  app.querySelectorAll('[data-collapse]').forEach((el) => {
    el.addEventListener('toggle', () => {
      state.uiExpanded[el.dataset.collapse] = el.open;
    });
  });
}

function analysisRequestPath() {
  const known = state.selectedOpp.length ? '&actual_opponent_ids=' + encodeURIComponent(state.selectedOpp.join(',')) : '';
  const home = '&own_is_home=' + (state.ownIsHome ? 'true' : 'false');
  const direction = state.opponentDirection ? '&opponent_on_letters=' + (state.opponentDirection === 'letters' ? 'true' : 'false') : '';
  const spieltyp = state.useSpieltyp ? '&use_spieltyp=true' : '';
  ensureDoublePairs();
  const p2 = state.selectedOwn.filter((id) => !state.doublePair1Ids.includes(String(id)));
  let pairs;
  let strongerPair;
  let fixedDoublesOn = '';
  let fixedOrder = '';
  if (state.editMode && state.editDoubles) {
    pairs = `&own_double_pairs=${encodeURIComponent(`${state.editDoubles.game5.join(',')};${state.editDoubles.game10.join(',')}`)}`;
    strongerPair = '&stronger_double_pair=1';
    fixedDoublesOn = '&fixed_doubles_on=5';
    fixedOrder = `&fixed_own_order=${encodeURIComponent(state.editOwnOrder.join(','))}`;
  } else {
    pairs = `&own_double_pairs=${encodeURIComponent(`${state.doublePair1Ids.join(',')};${p2.join(',')}`)}`;
    strongerPair = `&stronger_double_pair=${state.strongerDoublePair}`;
  }
  const ownTeam = `&own_team=${encodeURIComponent(state.ownTeam)}`;
  return `/api/analysis?own_player_ids=${encodeURIComponent(state.selectedOwn.join(','))}&opponent_team=${encodeURIComponent(state.opponentTeam)}${home}${known}${direction}${spieltyp}${pairs}${strongerPair}${ownTeam}${fixedOrder}${fixedDoublesOn}`;
}

async function fetchAnalysisResult() {
  const path = analysisRequestPath();
  try {
    return normalizeAnalysisResult(await api(path, { timeoutMs: ANALYSIS_REQUEST_TIMEOUT_MS }));
  } catch (e) {
    if (e.message !== '__timeout__') throw e;
    return normalizeAnalysisResult(await api(path, { timeoutMs: ANALYSIS_REQUEST_RETRY_TIMEOUT_MS }));
  }
}

async function runAnalysis() {
  if (!canAnalyze()) return;
  state.analysisLoading = true;
  syncHeader();
  render();
  const previous = state.result;
  try {
    const nextResult = await fetchAnalysisResult();
    if (state.editMode) {
      state.result = nextResult;
      state.optimalResult = state.optimalResult || nextResult;
    } else {
      state.result = nextResult;
      state.optimalResult = nextResult;
    }
  } catch (e) {
    const reason = e.message === '__timeout__' ? 'Zeitüberschreitung bei der Berechnung.' : `Berechnung fehlgeschlagen (${e.message}).`;
    if (previous?.recommendation && !previous.is_fallback) {
      const warnings = (previous.warnings || []).filter((w) => !w.endsWith(KEPT_RESULT_NOTE));
      state.result = { ...previous, warnings: [...warnings, `${reason} ${KEPT_RESULT_NOTE}`] };
    } else {
      state.result = clientStrengthFallbackResult(reason) || previous;
    }
  } finally {
    state.analysisLoading = false;
    syncHeader();
    render();
    if (state.pendingScrollToResult && !state.editMode) {
      state.pendingScrollToResult = false;
      scrollToResultPanel();
    }
  }
}

init();
