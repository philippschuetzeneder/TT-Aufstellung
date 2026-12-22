from __future__ import annotations
import json, os, socket, sys, threading, urllib.request, re
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse
from bs4 import BeautifulSoup
from .analytics_service import league_player_stats, lineup_stats, matchup_matrix, matchup_stats, player_stats, player_profile
from .analytics_validation_service import validate_analytics
from .engine_service import warm_up
from .lineup_analysis import analyze as analyze_lineup
from .analysis_cache import start_background_refresh, refresh_analysis_cache
from .player_analysis_service import list_leagues, list_players, list_teams
from .db import database_health, SessionLocal, create_all
from .db_routes import get_match
from .validation_service import validate_database
from .xttv_import import MATCH_URL, fetch_match, inspect_html
from .xttv_db_import import DEFAULT_LIMIT, import_one, import_new_reports, player_master_status, scan_import_reports
from .xttv_parser import parse_match
from .rc_import import import_rc_player, fetch_player_history, parse_player_history, bulk_import_rc
from .rc_matching import dry_run as rc_matching_dry_run, dry_run_all as rc_matching_dry_run_all
from .rc_matching import apply_matches as rc_apply_matches, apply_matches_all as rc_apply_matches_all
from .rc_index import import_index as rc_index_import, debug_search as rc_index_debug_search, sync_current_ratings_from_index
from .rc_events import debug_event as rc_event_debug
from .models import XttvPlayer, PlayerRatingSnapshot
from .data_refresh_service import run_data_refresh
from .doubles_service import suggest_pairs as suggest_double_pairs
from .spieltyp_service import bulk_import_text, list_spieltyp
from .query_cache import cached
from .api_auth import admin_required, extract_admin_token, path_requires_admin, token_is_valid
# Public answers that only change with a data update.
list_leagues, list_teams, list_players, league_player_stats, player_profile, suggest_double_pairs = (
    cached(f) for f in (list_leagues, list_teams, list_players, league_player_stats, player_profile, suggest_double_pairs)
)
ROOT=Path(__file__).resolve().parents[2]
RUNTIME_VERSION = "orientation-v9-incremental-frontier"
SOURCE_COMMIT = os.environ.get("SOURCE_COMMIT", "").strip() or "unknown"
STATIC_TYPES = {".html": "text/html", ".css": "text/css", ".mjs": "text/javascript", ".js": "text/javascript", ".svg": "image/svg+xml"}
PUBLIC_PAGES = frozenset({"index.html", "statistiken.html", "beschreibung.html", "impressum.html", "datenschutz.html"})
# Tools of the operator, opened with ?admin_token=...
ADMIN_PAGES = frozenset({"spieltyp-eingabe.html", "xttv-auto-import.html"})
SECURITY_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "strict-origin-when-cross-origin",
    "Permissions-Policy": "camera=(), microphone=(), geolocation=()",
}
CONTENT_SECURITY_POLICY = (
    "default-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; "
    "object-src 'none'; base-uri 'none'; form-action 'self'; frame-ancestors 'none'"
)


def static_file(url_path: str, *, admin: bool = False) -> Path | None:
    """Only the listed pages and src/ui are served; never backend code or scripts."""
    rel = "index.html" if url_path in ("", "/") else unquote(url_path).lstrip("/")
    try:
        target = (ROOT / rel).resolve()
        if target.suffix not in STATIC_TYPES or not target.is_file():
            return None
    except (OSError, ValueError):
        return None
    if target.parent == ROOT and target.suffix == ".html":
        return target if target.name in PUBLIC_PAGES or (admin and target.name in ADMIN_PAGES) else None
    return target if target.is_relative_to(ROOT / "src" / "ui") else None

def http_fetch(url,timeout=20):
    req=urllib.request.Request(url,headers={"User-Agent":"Mozilla/5.0 (compatible; TT-Aufstellung/0.1)","Accept":"text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8","Accept-Language":"de-AT,de;q=0.9,en;q=0.5","Referer":"https://oettv.xttv.at/ed/index.php"})
    try:
        with urllib.request.urlopen(req,timeout=timeout) as r:
            body=r.read(); charset=r.headers.get_content_charset() or "iso-8859-1"; text=body.decode(charset,errors="replace")
            return {"ok":True,"status":r.status,"content_type":r.headers.get_content_type(),"bytes":len(body),"text_preview":text[:1000]}
    except Exception as exc: return {"ok":False,"error":f"{type(exc).__name__}: {exc}"}

def debug_xttv(meid):
    url=MATCH_URL.format(meid=meid); result={"meid":meid,"url":url,"checks":[]}
    for host in ("oettv.xttv.at","www.oettv.xttv.at","xttv.oettv.info"):
        try: result["checks"].append({"method":f"DNS {host}","ok":True,"addresses":sorted({x[4][0] for x in socket.getaddrinfo(host,443,type=socket.SOCK_STREAM)})})
        except Exception as exc: result["checks"].append({"method":f"DNS {host}","ok":False,"error":f"{type(exc).__name__}: {exc}"})
    for label,candidate in [("direct HTTPS",url),("HTTP fallback",url.replace("https://","http://",1)),("www HTTPS",url.replace("https://oettv.xttv.at","https://www.oettv.xttv.at",1)),("legacy HTTPS",url.replace("https://oettv.xttv.at","https://xttv.oettv.info",1))]: result["checks"].append({"method":label,"url":candidate,**http_fetch(candidate)})
    result["direct_success"]=any(c.get("method")=="direct HTTPS" and c.get("ok") for c in result["checks"]); return result

def _norm(value: str) -> str:
    value=(value or "").lower(); value=value.replace("ä","a").replace("ö","o").replace("ü","u").replace("ß","ss"); return re.sub(r"[^a-z0-9]+","",value)

def find_xttv_players(name: str | None, team: str | None):
    with SessionLocal() as session: rows=session.query(XttvPlayer).order_by(XttvPlayer.name).all()
    normalized_name=_norm(name or ""); name_tokens=[_norm(t) for t in re.split(r"[\s,]+",name or "") if _norm(t)]; normalized_team=_norm(team or ""); matches=[]
    for r in rows:
        candidate_name=_norm(r.name); candidate_club=_norm(r.club or ""); score=0
        if normalized_name and candidate_name==normalized_name: score+=100
        elif normalized_name and all(t in candidate_name for t in name_tokens): score+=60
        if normalized_team:
            if normalized_team in candidate_club: score+=30
            elif normalized_team=="tragwein" and ("tragwein" in candidate_club or "kamig" in candidate_club or "trak" in candidate_club): score+=30
        if score: matches.append({"id":r.id,"external_player_id":r.external_player_id,"name":r.name,"club":r.club,"rc_player_id":r.rc_player_id,"score":score})
    matches.sort(key=lambda x:(-x["score"],x["name"])); return {"ok":True,"query":{"name":name,"team":team},"count":len(matches),"matches":matches[:20]}

def rc_history_debug(player_id:int):
    html,content_type=fetch_player_history(player_id); soup=BeautifulSoup(html,"html.parser"); tables=[]
    for ti,table in enumerate(soup.find_all("table")):
        rows=[]
        for row in table.find_all("tr")[:25]:
            cells=[" ".join(cell.stripped_strings) for cell in row.find_all(["th","td"])]
            if cells: rows.append(cells)
        tables.append({"index":ti,"rows":rows})
    parsed=None; parse_error=None
    try: parsed=parse_player_history(html)
    except Exception as exc: parse_error=f"{type(exc).__name__}: {exc}"
    return {"ok":True,"rc_player_id":player_id,"content_type":content_type,"html_bytes":len(html.encode("utf-8")),"table_count":len(tables),"tables":tables,"parsed":parsed,"parse_error":parse_error}

def rc_snapshot_check(player_id:int):
    with SessionLocal() as session:
        player=session.query(XttvPlayer).filter_by(rc_player_id=player_id).one_or_none()
        if player is None:return {"ok":False,"error":"No XTTV player mapped to RC player","rc_player_id":player_id}
        snapshots=session.query(PlayerRatingSnapshot).filter_by(player_id=player.id,source="ratingscentral").order_by(PlayerRatingSnapshot.observed_at.asc()).all(); dates=[s.observed_at.date().isoformat() for s in snapshots]; ratings=[s.rc_rating for s in snapshots]; deviations=[s.rc_deviation for s in snapshots]; unique_keys=len(set((s.observed_at,s.source) for s in snapshots))
        return {"ok":True,"player":{"db_id":player.id,"external_player_id":player.external_player_id,"rc_player_id":player.rc_player_id,"name":player.name,"club":player.club},"snapshot_count":len(snapshots),"unique_observation_keys":unique_keys,"first_observed_at":dates[0] if dates else None,"last_observed_at":dates[-1] if dates else None,"min_rating":min(ratings) if ratings else None,"max_rating":max(ratings) if ratings else None,"missing_deviation_count":sum(1 for v in deviations if v is None),"duplicate_dates":sorted({d for d in dates if dates.count(d)>1}),"first_5":[{"observed_at":s.observed_at.isoformat(),"rc_rating":s.rc_rating,"rc_deviation":s.rc_deviation} for s in snapshots[:5]],"last_5":[{"observed_at":s.observed_at.isoformat(),"rc_rating":s.rc_rating,"rc_deviation":s.rc_deviation} for s in snapshots[-5:]]}

class Handler(BaseHTTPRequestHandler):
    server_version = "TT-Aufstellung"
    sys_version = ""
    timeout = 30  # a stalled client must not keep a thread forever
    def end_headers(self):
        for name, value in SECURITY_HEADERS.items():
            self.send_header(name, value)
        super().end_headers()
    def send_json(self,payload,status=200):
        data=json.dumps(payload,ensure_ascii=False,default=str).encode("utf-8"); self.send_response(status); self.send_header("Content-Type","application/json; charset=utf-8"); self.send_header("Cache-Control","no-store, no-cache, must-revalidate, max-age=0"); self.send_header("Pragma","no-cache"); self.send_header("Content-Length",str(len(data))); self.end_headers(); self._write_body(data)
    def _write_body(self, data: bytes) -> None:
        if self.command != "HEAD":
            self.wfile.write(data)
    def do_HEAD(self):
        """Uptime monitors and link checkers ask with HEAD: same answer, no body."""
        if urlparse(self.path).path.startswith("/api/"):
            return self.send_json({"ok": False, "error": "HEAD not supported for API"}, 405)
        return self.do_GET()
    def _api_not_found(self):
        return self.send_json({"ok": False, "error": "API endpoint not found"}, 404)
    def _reject_unless_admin(self, path: str) -> bool:
        if not path_requires_admin(path):
            return False
        if not admin_required():
            return False
        if token_is_valid(extract_admin_token(self.headers)):
            return False
        self.send_json({"ok": False, "error": "Admin-Token erforderlich oder ungültig"}, 401)
        return True
    def _handle_data_refresh(self, query):
        restart = query.get("restart", ["1"])[0].strip().lower() in {"1", "true", "yes", "on"}
        return self.send_json(run_data_refresh(restart_server=restart))
    def do_POST(self):
        parsed=urlparse(self.path); query=parse_qs(parsed.query)
        try:
            if parsed.path == "/api/auth/status":
                return self.send_json({"ok": True, "admin_required": admin_required()})
            if self._reject_unless_admin(parsed.path):
                return
            length=int(self.headers.get("Content-Length","0") or 0)
            raw=self.rfile.read(length).decode("utf-8") if length else ""
            body=json.loads(raw) if raw.strip() else {}
            if parsed.path=="/api/spieltyp/bulk":
                text=body.get("text") or body.get("lines") or ""
                if isinstance(text,list):
                    text="\n".join(str(x) for x in text)
                return self.send_json(bulk_import_text(str(text)))
            if parsed.path=="/api/data/refresh":
                return self._handle_data_refresh(query)
            if parsed.path.startswith("/api/"):
                return self._api_not_found()
            return self.send_json({"ok":False,"error":"not found"},404)
        except json.JSONDecodeError:
            return self.send_json({"ok":False,"error":"invalid JSON body"},400)
        except Exception as exc:
            return self.send_json({"ok":False,"error":f"{type(exc).__name__}: {exc}"},500)
    def do_GET(self):
        parsed=urlparse(self.path); query=parse_qs(parsed.query)
        try: meid=int(query.get("meid",["437757"])[0])
        except ValueError: return self.send_json({"ok":False,"error":"meid must be an integer"},400)
        try:
            if parsed.path == "/api/auth/status":
                return self.send_json({"ok": True, "admin_required": admin_required()})
            if self._reject_unless_admin(parsed.path):
                return
            if parsed.path=="/health": return self.send_json({"ok":True,"runtime_version":RUNTIME_VERSION,"source_commit":SOURCE_COMMIT})
            if parsed.path=="/api/runtime-version": return self.send_json({"ok":True,"runtime_version":RUNTIME_VERSION,"source_commit":SOURCE_COMMIT})
            if parsed.path=="/api/db/health": return self.send_json(database_health())
            if parsed.path=="/api/db/validate": return self.send_json(validate_database())
            if parsed.path=="/api/analytics/validate": return self.send_json(validate_analytics())
            if parsed.path=="/api/db/match": return self.send_json(get_match(meid))
            if parsed.path=="/api/analytics/players":
                league = query.get("league", [None])[0]
                if not league and admin_required() and not token_is_valid(extract_admin_token(self.headers)):
                    return self.send_json({"ok": False, "error": "league ist erforderlich"}, 400)
                return self.send_json(league_player_stats(league) if league else player_stats())
            if parsed.path=="/api/analytics/player-profile":
                league = query.get("league", [None])[0]
                player_id = query.get("player_id", [None])[0]
                if not league or not player_id:
                    return self.send_json({"ok": False, "error": "league und player_id sind erforderlich"}, 400)
                return self.send_json(player_profile(league, player_id, query.get("opponent_id", [None])[0]))
            if parsed.path=="/api/analytics/lineups": return self.send_json(lineup_stats(query.get("team",[None])[0]))
            if parsed.path=="/api/analytics/matchups": return self.send_json(matchup_stats(query.get("player_id",[None])[0],query.get("opponent_id",[None])[0]))
            if parsed.path=="/api/analytics/matchup-matrix": return self.send_json(matchup_matrix())
            if parsed.path=="/api/analysis/cache-refresh": return self.send_json(refresh_analysis_cache())
            if parsed.path=="/api/data/refresh": return self._handle_data_refresh(query)
            if parsed.path=="/api/leagues": return self.send_json(list_leagues())
            if parsed.path=="/api/teams": return self.send_json(list_teams(query.get("league",[None])[0]))
            if parsed.path=="/api/teams/players": return self.send_json(list_players(query.get("team",[""])[0], query.get("league",[None])[0]))
            if parsed.path=="/api/xttv/player-find": return self.send_json(find_xttv_players(query.get("name",[None])[0],query.get("team",[None])[0]))
            if parsed.path=="/api/xttv/player-master-status": return self.send_json(player_master_status())
            if parsed.path=="/api/rc/events/debug":
                raw=query.get("event_id",[""])[0].strip()
                if not raw.isdigit(): return self.send_json({"ok":False,"error":"event_id must be numeric"},400)
                return self.send_json(rc_event_debug(int(raw)))
            if parsed.path=="/api/rc/index/debug-search":
                surname=query.get("surname",[""])[0].strip()
                if not surname:return self.send_json({"ok":False,"error":"surname is required"},400)
                return self.send_json(rc_index_debug_search(surname))
            if parsed.path=="/api/rc/index/import":
                try: limit=min(max(int(query.get("limit",["30"])[0]),1),500); offset=max(int(query.get("offset",["0"])[0]),0); force=query.get("force",["0"])[0] in {"1","true","yes"}
                except ValueError:return self.send_json({"ok":False,"error":"limit and offset must be integers"},400)
                return self.send_json(rc_index_import(limit=limit,offset=offset,force=force))
            if parsed.path=="/api/rc/debug-history":
                raw=query.get("player_id",[""])[0].strip()
                if not raw.isdigit():return self.send_json({"ok":False,"error":"player_id must be numeric"},400)
                return self.send_json(rc_history_debug(int(raw)))
            if parsed.path=="/api/rc/check":
                raw=query.get("player_id",[""])[0].strip()
                if not raw.isdigit():return self.send_json({"ok":False,"error":"player_id must be numeric"},400)
                return self.send_json(rc_snapshot_check(int(raw)))
            if parsed.path=="/api/rc/match-dry-run":
                try: limit=min(max(int(query.get("limit",["30"])[0]),1),100); offset=max(int(query.get("offset",["0"])[0]),0)
                except ValueError:return self.send_json({"ok":False,"error":"limit and offset must be integers"},400)
                return self.send_json(rc_matching_dry_run(limit=limit,offset=offset))
            if parsed.path=="/api/rc/match-dry-run-all": return self.send_json(rc_matching_dry_run_all())
            if parsed.path=="/api/rc/match-apply":
                try: limit=min(max(int(query.get("limit",["200"])[0]),1),500); offset=max(int(query.get("offset",["0"])[0]),0)
                except ValueError:return self.send_json({"ok":False,"error":"limit and offset must be integers"},400)
                import_history=query.get("import_history",["1"])[0] in {"1","true","yes"}
                return self.send_json(rc_apply_matches(limit=limit,offset=offset,import_history=import_history))
            if parsed.path=="/api/rc/match-apply-all":
                try: batch=min(max(int(query.get("batch_size",["200"])[0]),1),500)
                except ValueError:return self.send_json({"ok":False,"error":"batch_size must be an integer"},400)
                import_history=query.get("import_history",["1"])[0] in {"1","true","yes"}
                return self.send_json(rc_apply_matches_all(batch_size=batch,import_history=import_history))
            if parsed.path=="/api/rc/sync-ratings-from-index":
                try: batch=min(max(int(query.get("batch_size",["500"])[0]),1),2000)
                except ValueError:return self.send_json({"ok":False,"error":"batch_size must be an integer"},400)
                return self.send_json(sync_current_ratings_from_index(batch_size=batch))
            if parsed.path=="/api/rc/bulk":
                try: limit=min(max(int(query.get("limit",["30"])[0]),1),300); offset=max(int(query.get("offset",["0"])[0]),0)
                except ValueError:return self.send_json({"ok":False,"error":"limit and offset must be integers"},400)
                return self.send_json(bulk_import_rc(limit=limit,offset=offset))
            team_prefix="/api/teams/"
            if parsed.path.startswith(team_prefix) and parsed.path.endswith("/players"):
                team_name=unquote(parsed.path[len(team_prefix):-len("/players")]); return self.send_json(list_players(team_name))
            if parsed.path=="/api/doubles/suggest":
                raw_ids=query.get("player_ids",[""])[0]
                ids=[v.strip() for v in raw_ids.split(",") if v.strip()]
                team=query.get("team",[""])[0].strip() or None
                league=query.get("league",[None])[0]
                return self.send_json(suggest_double_pairs(tuple(ids), team=team, league=league))
            if parsed.path=="/api/spieltyp":
                raw_ids=query.get("pass_ids",[""])[0]
                pass_ids=[v.strip() for v in raw_ids.split(",") if v.strip()] if raw_ids else None
                return self.send_json(list_spieltyp(pass_ids))
            if parsed.path=="/api/analysis":
                own=[v.strip() for v in query.get("own_player_ids",[""])[0].split(",") if v.strip()]; opponent=query.get("opponent_team",[""])[0].strip(); raw=query.get("actual_opponent_ids",[""])[0]; actual=[v.strip() for v in raw.split(",") if v.strip()] if raw else None
                raw_home=query.get("own_is_home",[""])[0].strip().lower(); own_is_home=None
                if raw_home in ("1","true","home","yes"): own_is_home=True
                elif raw_home in ("0","false","away","no"): own_is_home=False
                raw_direction=query.get("opponent_on_letters",[""])[0].strip().lower(); opponent_on_letters=None
                if raw_direction in ("1","true","letters","a-d","abcd","horizontal"): opponent_on_letters=True
                elif raw_direction in ("0","false","numbers","1-4","vertical"): opponent_on_letters=False
                use_spieltyp=query.get("use_spieltyp",["0"])[0].strip().lower() in {"1","true","yes","on"}
                raw_pairs=query.get("own_double_pairs",[""])[0].strip()
                own_double_pairs=None
                if raw_pairs:
                    own_double_pairs=[]
                    for chunk in raw_pairs.split(";"):
                        chunk=chunk.strip()
                        if not chunk:
                            continue
                        pair=[v.strip() for v in chunk.split(",") if v.strip()]
                        if len(pair)!=2:
                            return self.send_json({"ok":False,"error":"own_double_pairs must be two pairs of two ids, e.g. id1,id2;id3,id4"},400)
                        own_double_pairs.append(pair)
                    if len(own_double_pairs)!=2:
                        return self.send_json({"ok":False,"error":"own_double_pairs must contain exactly two pairs"},400)
                try:
                    stronger_double_pair=int(query.get("stronger_double_pair",["1"])[0].strip())
                except ValueError:
                    return self.send_json({"ok":False,"error":"stronger_double_pair must be 1 or 2"},400)
                own_team=query.get("own_team",[""])[0].strip() or None
                raw_fixed=query.get("fixed_own_order",[""])[0].strip()
                fixed_own_order=[v.strip() for v in raw_fixed.split(",") if v.strip()] if raw_fixed else None
                raw_doubles_on=query.get("fixed_doubles_on",[""])[0].strip()
                fixed_doubles_on=int(raw_doubles_on) if raw_doubles_on else None
                return self.send_json(analyze_lineup(own,opponent,actual,int(query.get("opponent_limit",["24"])[0]),own_is_home=own_is_home,use_spieltyp=use_spieltyp,own_double_pairs=own_double_pairs,stronger_double_pair=stronger_double_pair,own_team=own_team,opponent_on_letters=opponent_on_letters,fixed_own_order=fixed_own_order,fixed_doubles_on=fixed_doubles_on))
            if parsed.path=="/api/xttv/debug":return self.send_json(debug_xttv(meid))
            if parsed.path=="/api/xttv/fetch":return self.send_json({"meid":meid,**http_fetch(MATCH_URL.format(meid=meid))})
            if parsed.path=="/api/xttv/inspect":
                html,status,content_type,url=fetch_match(meid); inspection=inspect_html(html); inspection.update({"meid":meid,"status":status,"content_type":content_type,"url":url}); return self.send_json(inspection)
            if parsed.path=="/api/xttv/parse":
                html,status,content_type,url=fetch_match(meid); return self.send_json({"meid":meid,"status":status,"content_type":content_type,"url":url,**parse_match(html,meid)})
            if parsed.path=="/api/xttv/import":return self.send_json({"meid":meid,**import_one(meid)})
            if parsed.path=="/api/xttv/scan-import":
                try:
                    limit=int(query.get("limit",[str(DEFAULT_LIMIT)])[0])
                    start_raw=query.get("start",[None])[0]
                    end_raw=query.get("end",[None])[0]
                    direction=(query.get("direction",["forward"])[0] or "forward").strip().lower()
                except ValueError:
                    return self.send_json({"ok":False,"error":"limit/start/end must be integers"},400)
                if start_raw is not None and end_raw is not None:
                    try:
                        return self.send_json(scan_import_reports(
                            start=int(start_raw), end=int(end_raw), limit=limit, direction=direction,
                        ))
                    except ValueError as exc:
                        return self.send_json({"ok":False,"error":str(exc)},400)
                return self.send_json(import_new_reports(limit=limit))
            if parsed.path=="/api/rc/import":
                raw_rc_id=query.get("player_id",[""])[0].strip()
                if not raw_rc_id or not raw_rc_id.isdigit():return self.send_json({"ok":False,"error":"player_id must be a numeric RatingsCentral player ID"},400)
                return self.send_json(import_rc_player(int(raw_rc_id),xttv_player_id=query.get("xttv_player_id",[None])[0],xttv_external_player_id=query.get("xttv_external_player_id",[None])[0],xttv_name=query.get("xttv_name",[None])[0],xttv_club=query.get("xttv_club",[None])[0]))
        except ConnectionError:raise
        except ValueError as exc:return self.send_json({"ok":False,"error":str(exc)},400)
        except Exception as exc:return self.send_json({"ok":False,"error":f"{type(exc).__name__}: {exc}"},500)
        if parsed.path.startswith("/api/"):
            return self._api_not_found()
        admin=not admin_required() or token_is_valid(query.get("admin_token",[""])[0].strip())
        target=static_file(parsed.path,admin=admin)
        if target is None:return self.send_error(404)
        content=target.read_bytes(); self.send_response(200); self.send_header("Content-Type",STATIC_TYPES[target.suffix]+"; charset=utf-8"); target.name in ADMIN_PAGES or self.send_header("Content-Security-Policy",CONTENT_SECURITY_POLICY); self.send_header("Cache-Control","no-store, no-cache, must-revalidate, max-age=0"); self.send_header("Pragma","no-cache"); self.send_header("Content-Length",str(len(content))); self.end_headers(); self._write_body(content)

class Server(ThreadingHTTPServer):
    # The default of 5 refuses connections while the models are being built after a restart.
    request_queue_size = 128
    daemon_threads = True

    def handle_error(self, request, client_address):
        # Somebody closed the page before the answer was complete: nothing to report.
        if not isinstance(sys.exc_info()[1], (ConnectionError, TimeoutError)):
            super().handle_error(request, client_address)

def main():
    create_all()
    start_background_refresh(); threading.Thread(target=warm_up, name="engine-warm-up", daemon=True).start(); Server(("0.0.0.0",int(os.environ.get("PORT","10000"))),Handler).serve_forever()
if __name__=="__main__":main()
