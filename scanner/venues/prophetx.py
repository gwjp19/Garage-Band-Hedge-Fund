"""ProphetX market data through the Trading API (needs the PROPHET_X_* keys; reads only, no orders)."""
import datetime as dt, json, os, time
import requests
from .base import Side, VenueGame, Quote
import base64, datetime as dt, json, os, time

BASE = "https://cash.api.prophetx.co/partner"
SESSION_FILE = os.path.expanduser("~/.prophetx_session.json")
PAUSE = 1.0
FEE_ON_WINNINGS = 0.02
TOURNAMENTS = {"cbb": 648, "nba": 132, "nhl": 234, "nfl": 31, "cfb": 27653, "wcbb": 1600000230}

S = requests.Session(); S.headers["Accept-Encoding"] = "gzip"
_last = [0.0]


def cost(american):
    """Cost of a $1 contract at these American odds, or None if the price is missing or not a number."""
    try: a = float(american)
    except (TypeError, ValueError): return None
    if -100 < a < 100: return None
    return round(-a / (-a + 100), 4) if a < 0 else round(100 / (a + 100), 4)


def _expiry_s(v):
    v = float(v or 0)
    return v / 1e9 if v > 1e15 else v / 1e3 if v > 1e11 else v


SANDBOX = False


def configure():
    """PROPHET_X_ENV=sandbox switches to ProphetX's sandbox (demo money, its own account and keys)."""
    global BASE, SESSION_FILE, SANDBOX
    SANDBOX = os.environ.get("PROPHET_X_ENV", "").lower() == "sandbox"
    BASE = "https://api.sandbox.prophetx.dev/partner" if SANDBOX else "https://cash.api.prophetx.co/partner"
    SESSION_FILE = os.path.expanduser("~/.prophetx_sandbox_session.json" if SANDBOX else "~/.prophetx_session.json")


def login(force=False, margin=60):
    """Reuse the saved session while it has more than `margin` seconds left; every fresh login uses up a session on the key."""
    configure()
    if not force:
        try:
            d = json.load(open(SESSION_FILE))
            if _expiry_s(d.get("access_expire_time")) > time.time() + margin:
                S.headers["Authorization"] = f"Bearer {d['access_token']}"; return
        except (OSError, ValueError, KeyError):
            pass
    pre = "PROPHET_X_SANDBOX_" if SANDBOX else "PROPHET_X_"
    ak = os.environ.get(pre + "ACCESS_KEY")
    sk = os.environ.get(pre + "SECRECT_KEY") or os.environ.get(pre + "SECRET_KEY")
    if not (ak and sk): raise RuntimeError(f"{pre}ACCESS_KEY / {pre}SECRET_KEY not in the env file")
    r = S.post(f"{BASE}/auth/login", json={"access_key": ak, "secret_key": sk}, timeout=15)
    d = (r.json().get("data") or {}) if r.ok else {}
    if not d.get("access_token"): raise RuntimeError(f"ProphetX login failed: HTTP {r.status_code} {r.text[:200]}")
    with open(SESSION_FILE, "w") as f: json.dump(d, f)
    os.chmod(SESSION_FILE, 0o600)
    S.headers["Authorization"] = f"Bearer {d['access_token']}"


def get(path, **params):
    for attempt in range(6):
        wait = PAUSE - (time.time() - _last[0])
        if wait > 0: time.sleep(wait)
        _last[0] = time.time()
        r = S.get(BASE + path, params=params, timeout=20)
        if r.status_code == 429:
            time.sleep(float(r.headers.get("Retry-After") or 5 * (attempt + 1))); continue
        if r.status_code == 401:
            login(force=True); continue
        if r.status_code == 404: return {}
        r.raise_for_status(); return r.json()
    return {}


def list_games(sport):
    tid = TOURNAMENTS.get(sport)
    if tid is None: return []
    evs = ((get("/mm/get_sport_events", tournament_id=tid).get("data") or {}).get("sport_events")) or []
    games = []
    for e in evs:
        comps = e.get("competitors") or []
        if len(comps) != 2 or e.get("status") not in (None, "not_started", "live", "in_progress"): continue
        start = dt.datetime.fromisoformat(e["scheduled"].replace("Z", "+00:00")).timestamp()
        games.append(VenueGame("prophetx", str(e["event_id"]), sport,
                               [Side(str(c["id"]), c.get("display_name") or c["name"]) for c in comps], start,
                               {"name": e.get("name"), "status": e.get("status")}))
    return games


def _moneyline(markets):
    ml = [m for m in markets if str(m.get("type")).lower() == "moneyline"]
    full = [m for m in ml if "half" not in str(m.get("name", "")).lower() and "period" not in str(m.get("name", "")).lower()
            and "quarter" not in str(m.get("name", "")).lower()]
    return (full or [None])[0]


def _markets_by_event(data):
    """get_multiple_markets' layout isn't documented; accept the shapes it's likely to have."""
    out = {}
    if isinstance(data, dict) and isinstance(data.get("markets"), list):
        for m in data["markets"]:
            if m.get("event_id") is not None: out.setdefault(str(m["event_id"]), []).append(m)
        if out: return out
    if isinstance(data, dict):
        for k, v in data.items():
            if isinstance(v, dict): v = v.get("markets")
            if isinstance(v, list) and str(k).isdigit(): out[str(k)] = v
        if out: return out
    if isinstance(data, list):
        for e in data:
            if isinstance(e, dict) and e.get("event_id") is not None:
                out[str(e["event_id"])] = e.get("markets") or []
    return out


def _quote(g, markets, ts):
    m = _moneyline(markets or [])
    if not m: return Quote([None, None], [0, 0], ["", ""], ts, False, "no moneyline")
    by_comp = {str(sel[0].get("competitor_id")): sel for sel in (m.get("selections") or []) if sel}
    ask, qty, route = [], [], []
    for side in g.sides:
        levels = [x for x in (by_comp.get(side.key) or []) if cost(x.get("price")) is not None]
        if not levels: ask.append(None); qty.append(0); route.append(""); continue
        best = min(levels, key=lambda x: cost(x["price"]))
        ask.append(cost(best["price"])); qty.append(best.get("value", best.get("quantity", 0)))   # docs: size from "value"
        route.append(f"{int(float(best['price'])):+d}")
    return Quote(ask, qty, route, ts, None not in ask, "" if None not in ask else "one side empty")


def _safe_quote(g, markets, ts):
    try: return _quote(g, markets, ts)
    except Exception as e:
        return Quote([None, None], [0, 0], ["", ""], ts, False, f"couldn't read market: {repr(e)[:80]}")


BATCH_OK = [True]


def quotes(games):
    """Quotes for many games at once, keyed by game id."""
    out = {}
    for i in range(0, len(games), 10):
        batch = games[i:i + 10]
        if BATCH_OK[0]:
            d = get("/v4/mm/get_multiple_markets", event_ids=",".join(g.game_id for g in batch))
            by_ev = _markets_by_event(d.get("data"))
            if by_ev:
                ts = time.time()
                for g in batch: out[g.game_id] = _safe_quote(g, by_ev.get(g.game_id), ts)
                continue
            BATCH_OK[0] = False
            print("prophetx: couldn't read the batch reply, using one request per event. reply shape:",
                  str(d)[:300])
        for g in batch:
            d = get("/v4/mm/get_markets", event_id=g.game_id)
            out[g.game_id] = _safe_quote(g, ((d.get("data") or {}).get("markets")), time.time())
    return out


def moneyline_info(event_id):
    """For the live feed: the full-game moneyline's market id, which outcome_id is which team (competitor_id), and the starting price levels per competitor."""
    d = get("/v4/mm/get_markets", event_id=event_id)
    m = _moneyline(((d.get("data") or {}).get("markets")) or [])
    if not m: return None
    outcome_to_comp, levels = {}, {}
    for sel in m.get("selections") or []:
        if not sel: continue
        comp = str(sel[0].get("competitor_id")); outcome_to_comp[sel[0].get("outcome_id")] = comp
        levels[comp] = sel
    return {"market_id": m.get("id"), "outcome_to_comp": outcome_to_comp, "levels": levels}


def best(levels):
    """(cost, size, american odds) of the cheapest level, or (None, 0, None)."""
    ok = [x for x in levels or [] if cost(x.get("price")) is not None]
    if not ok: return None, 0.0, None
    b = min(ok, key=lambda x: cost(x["price"]))
    return cost(b["price"]), float(b.get("value") or b.get("quantity") or 0), b["price"]

def log(*a): print(time.strftime("%H:%M:%S"), *a, flush=True)


def decode(x):
    """ProphetX messages nest JSON in strings and base64; peel layers until we reach a dict/list."""
    for _ in range(4):
        if isinstance(x, (dict, list)): return x
        if not isinstance(x, str): return None
        try: x = json.loads(x); continue
        except ValueError: pass
        try: x = base64.b64decode(x).decode()
        except Exception: return None
    return x if isinstance(x, (dict, list)) else None
