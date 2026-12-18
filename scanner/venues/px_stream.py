"""Kalshi vs ProphetX, live: both exchanges' books over websockets, every gap timed to the millisecond, paper trades recorded."""
import argparse, asyncio, base64, csv, json, os, time, uuid
from collections import defaultdict
import websockets
from dotenv import load_dotenv
from .. import config
from ..fees import kalshi_fee
from ..match import match
from .stream import KalshiBook, KALSHI_WS, kalshi_headers
from ..venues import auth, kalshi as kalshi_rest, prophetx as px
from ..venues.auth import load_kalshi_key
from . import px_orders, orders

MIN_EDGE = 0.02
WINDOW_H = (-4.5, 3.0)
REMATCH_MIN = 30
RAW_TO_LOG = 30
GAPS = ["gap_id", "kalshi_event", "px_event", "sport", "buy_on_kalshi", "buy_on_px", "phase", "opened_utc",
        "closed_utc", "seconds_open", "seconds_at_edge", "max_profit", "open_profit", "updates_while_open", "trigger_venue", "close_reason"]
TRADES = ["trade_id", "gap_id", "ts_utc", "sport", "phase", "kalshi_event", "px_event", "buy_on_kalshi", "kalshi_price",
          "kalshi_qty", "kalshi_route", "buy_on_px", "px_price", "px_odds", "px_value", "kalshi_fee", "px_fee", "profit",
          "trigger_venue"]
LATENCY = ["trade_id", "trigger_venue", "exchange_ts_utc", "received_ts_utc", "feed_delay_ms", "decide_ms"]


def utc(ts): return time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(ts)) + f".{int(ts % 1 * 1000):03d}Z"
def log(*a): print(time.strftime("%H:%M:%S"), *a, flush=True)


class Writer:
    def __init__(self, folder): self.folder = folder; os.makedirs(folder, exist_ok=True)
    def write(self, name, header, rows):
        if not rows: return
        p = os.path.join(self.folder, name); new = not os.path.exists(p)
        with open(p, "a", newline="") as f:
            w = csv.DictWriter(f, fieldnames=header, extrasaction="ignore")
            if new: w.writeheader()
            w.writerows(rows)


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


class PXStream:
    def __init__(self, a, kalshi_key):
        self.a, self.kalshi_key = a, kalshi_key
        self.out = Writer(a.data_dir)
        self.kbooks = defaultdict(KalshiBook); self.k_live = set()
        self.pairs = []                       # (kg, pg, k2p)
        self.by_ticker, self.by_px = {}, {}
        self.px_info = {}
        self.open = {}                        # (kalshi_event, i) -> gap dict
        self.px_ready = set()                 # events whose ProphetX book is current (live feed is up)
        self.px_seen_ws = set()
        self.raw_logged = 0; self.px_msgs = 0; self.k_msgs = 0; self.trades = 0
        self.executor = None                  # px_orders.PXExecutor (dry run unless --live)

    def kalshi_quote(self, kg):
        t = [s.key for s in kg.sides]
        if not all(x in self.k_live for x in t): return None
        ask, qty, route = [], [], []
        for i in (0, 1):
            no_i, no_q = self.kbooks[t[i]].best_bid("no")
            yes_o, yes_q = self.kbooks[t[1 - i]].best_bid("yes")
            opts = []
            if no_i is not None: opts.append((round(1 - no_i, 4), no_q, f"YES {t[i]}"))
            if yes_o is not None: opts.append((round(1 - yes_o, 4), yes_q, f"NO {t[1 - i]}"))
            if not opts: return None
            p, q, r = min(opts, key=lambda x: x[0]); ask.append(p); qty.append(q); route.append(r)
        return ask, qty, route

    def evaluate(self, pair, venue, ex_ts, rx):
        kg, pg, k2p = pair
        info = self.px_info.get(pg.game_id)
        if pg.game_id not in self.px_ready: return   # don't compare against a stale startup price
        kq = self.kalshi_quote(kg)
        if not info or not kq: return
        t0 = time.time(); phase = "live" if t0 >= pg.start_ts else "pre-game"
        for i in (0, 1):
            j = k2p[1 - i]
            kp = kq[0][i]
            pp, pval, podds = px.best(info["levels"].get(pg.sides[j].key))
            key = (kg.game_id, i)
            if kp is None or pp is None or not (0.02 <= kp <= 0.98 and 0.02 <= pp <= 0.98):
                if key in self.open: self.close(key, "no price", t0)
                continue
            kf, pf = kalshi_fee(1, kp), round(px.FEE_ON_WINNINGS * (1 - pp), 4)
            profit = round(1 - kp - pp - kf - pf, 4)
            if profit <= 0:
                if key in self.open: self.close(key, "price", t0)
                continue
            g = self.open.get(key)
            if g is None:
                g = self.open[key] = {"gap_id": uuid.uuid4().hex[:10], "kalshi_event": kg.game_id, "px_event": pg.game_id,
                                      "sport": kg.sport, "buy_on_kalshi": kg.sides[i].name, "buy_on_px": pg.sides[j].name,
                                      "phase": phase, "_t0": t0, "opened_utc": utc(t0), "max_profit": profit,
                                      "open_profit": profit, "updates_while_open": 0, "trigger_venue": venue, "_traded": False,
                                      "_edge_since": None, "_edge_sec": 0.0}
            g["updates_while_open"] += 1; g["max_profit"] = max(g["max_profit"], profit)
            if self.executor and profit >= MIN_EDGE and not g.get("_live") and phase == "live":
                lv = [x for x in info["levels"].get(pg.sides[j].key) or [] if px.cost(x.get("price")) is not None]
                if lv:
                    level = min(lv, key=lambda x: px.cost(x["price"]))
                    other = pg.sides[k2p[i]].key; ev = pg.game_id
                    g["_live"] = self.executor.consider(kg, pg, i, j, kp, kq[1][i], kq[2][i], level,
                                                        lambda ev=ev, other=other: self.px_info[ev]["levels"].get(other), rx,
                                                        meta={"gap_id": g["gap_id"], "trigger_venue": venue,
                                                              "feed_delay_ms": round((rx - ex_ts) * 1000, 1) if ex_ts else ""})
            if profit >= MIN_EDGE and g["_edge_since"] is None: g["_edge_since"] = t0          # edge (2c+) starts
            elif profit < MIN_EDGE and g["_edge_since"] is not None:                          # edge ends, gap stays open
                g["_edge_sec"] += t0 - g["_edge_since"]; g["_edge_since"] = None
            if profit >= MIN_EDGE and not g["_traded"]:
                g["_traded"] = True; self.trades += 1
                tid = uuid.uuid4().hex[:10]
                self.out.write("px_trades.csv", TRADES, [{
                    "trade_id": tid, "gap_id": g["gap_id"], "ts_utc": utc(t0), "sport": kg.sport, "phase": phase,
                    "kalshi_event": kg.game_id, "px_event": pg.game_id, "buy_on_kalshi": kg.sides[i].name,
                    "kalshi_price": kp, "kalshi_qty": kq[1][i], "kalshi_route": kq[2][i], "buy_on_px": pg.sides[j].name,
                    "px_price": pp, "px_odds": podds, "px_value": pval, "kalshi_fee": kf, "px_fee": pf,
                    "profit": profit, "trigger_venue": venue}])
                self.out.write("px_latency.csv", LATENCY, [{
                    "trade_id": tid, "trigger_venue": venue, "exchange_ts_utc": utc(ex_ts) if ex_ts else "",
                    "received_ts_utc": utc(rx), "feed_delay_ms": round((rx - ex_ts) * 1000, 1) if ex_ts else "",
                    "decide_ms": round((time.time() - rx) * 1000, 2)}])
                log(f"PAPER TRADE {profit*100:.1f}c {phase}: Kalshi {kg.sides[i].name} {kp:.2f} + "
                    f"ProphetX {pg.sides[j].name} {pp:.3f} ({podds}), triggered by {venue}")

    def close(self, key, why, now):
        g = self.open.pop(key)
        if g["_edge_since"] is not None: g["_edge_sec"] += now - g["_edge_since"]
        g["seconds_at_edge"] = round(g["_edge_sec"], 3)   # total time the gap was at MIN_EDGE or more
        self.out.write("px_gaps.csv", GAPS, [{**g, "closed_utc": utc(now), "seconds_open": round(now - g["_t0"], 3),
                                             "close_reason": why}])

    async def kalshi(self):
        tickers = list(self.by_ticker)
        if not tickers: return
        while True:
            self.k_live.clear(); last_seq = {}
            try:
                async with websockets.connect(KALSHI_WS, additional_headers=kalshi_headers(os.environ["KALSHI_KEY_ID"], self.kalshi_key),
                                              ping_interval=10, max_size=None) as ws:
                    for n in range(0, len(tickers), 100):
                        await ws.send(json.dumps({"id": n // 100 + 1, "cmd": "subscribe", "params": {
                            "channels": ["orderbook_delta"], "market_tickers": tickers[n:n + 100]}}))
                    log(f"kalshi: connected, {len(tickers)} markets")
                    async for raw in ws:
                        rx = time.time(); m = json.loads(raw); typ = m.get("type"); msg = m.get("msg") or {}
                        if typ not in ("orderbook_snapshot", "orderbook_delta"): continue
                        sid, seq = m.get("sid"), m.get("seq")
                        if seq is not None and sid in last_seq and seq != last_seq[sid] + 1:
                            raise RuntimeError(f"sequence gap on sid {sid}")
                        if seq is not None: last_seq[sid] = seq
                        t = msg.get("market_ticker"); book = self.kbooks[t]; self.k_msgs += 1
                        if typ == "orderbook_snapshot": book.snapshot(msg); self.k_live.add(t)
                        elif t in self.k_live: book.delta(msg)
                        else: continue
                        ex = msg.get("ts_ms") or m.get("sending_ts_ms")
                        if t in self.by_ticker: self.evaluate(self.by_ticker[t], "kalshi", ex / 1000 if ex else None, rx)
            except asyncio.CancelledError: raise
            except Exception as e:
                log("kalshi: disconnected:", repr(e)[:150], "- reconnecting in 3 s"); await asyncio.sleep(3)

    async def prophetx(self):
        events = list(self.by_px)
        if not events: return
        while True:
            try:
                cfg = (await asyncio.to_thread(px.get, "/websocket/connection-config")) or {}
                cfg = cfg.get("data", cfg)
                url = f"wss://{cfg['ws_host']}/app/{cfg['key']}?protocol=7&client=gbhf&version=1.0"
                async with websockets.connect(url, ping_interval=None, max_size=None) as ws:
                    socket_id = None
                    while socket_id is None:
                        m = json.loads(await ws.recv())
                        if m.get("event") == "pusher:connection_established":
                            socket_id = decode(m.get("data"))["socket_id"]
                    reg = await asyncio.to_thread(self.register, socket_id, events)
                    await ws.send(json.dumps({"event": "pusher:signin", "data": reg["authenticated"]}))
                    for ch in reg.get("authorized_channel") or []:
                        await ws.send(json.dumps({"event": "pusher:subscribe",
                                                  "data": {"auth": ch["auth"], "channel": ch["channel_name"]}}))
                    self.px_ready.clear(); self.px_seen_ws = set()
                    asyncio.get_running_loop().run_in_executor(None, self.refresh_px, events)
                    log(f"prophetx: connected, {len(reg.get('authorized_channel') or [])} channels "
                        f"(limit {reg.get('channel_limit')}), rejected: {reg.get('rejected') or 'none'}")
                    async for raw in ws:
                        rx = time.time(); m = json.loads(raw); ev = m.get("event", "")
                        if ev == "pusher:ping": await ws.send(json.dumps({"event": "pusher:pong", "data": {}})); continue
                        if self.raw_logged < RAW_TO_LOG and ev.endswith("market_selections"):
                            self.raw_logged += 1
                            env = decode(m.get("data")) or {}
                            body = decode(env.get("payload")) if isinstance(env, dict) else None
                            with open(os.path.join(self.a.data_dir, "px_events.log"), "a") as f:
                                f.write(json.dumps({"envelope": {k: v for k, v in env.items() if k != "payload"} if isinstance(env, dict) else None,
                                                    "payload": body})[:6000] + "\n")
                        if ev.endswith("market_selections"): self.px_update(m, rx)
                        elif ev in ("pusher:error",): log("prophetx error:", str(m)[:200])
                        elif not ev.startswith("pusher"):
                            if self.executor and "tournament" not in ev:    # our own orders (private user channel)
                                env = decode(m.get("data")) or {}
                                body = decode(env.get("payload")) if isinstance(env, dict) and "payload" in env else env
                                self.executor.p.on_ws(body, rx)
                                with open(os.path.join(self.a.data_dir, "px_order_events.log"), "a") as f:
                                    f.write(json.dumps({"t": rx, "event": ev, "body": body})[:4000] + "\n")
                            self.on_px_other(ev, m, rx)                     # trade prints (tournament channels)
            except asyncio.CancelledError: raise
            except Exception as e:
                log("prophetx: disconnected:", repr(e)[:150], "- reconnecting in 5 s"); await asyncio.sleep(5)

    def on_px_other(self, ev, m, rx):
        """Other ProphetX broadcasts (e.g. trade prints); subclasses use them."""

    def refresh_px(self, events):
        """Once subscribed, re-read each game's current ProphetX book (the feed only sends changes)."""
        for ev in events:
            if ev in self.px_seen_ws: self.px_ready.add(ev); continue
            try: info = px.moneyline_info(ev)
            except Exception as e: log("prophetx refresh", ev, repr(e)[:80]); continue
            if info and ev not in self.px_seen_ws:
                self.px_info[ev] = info
            self.px_ready.add(ev)
        log(f"prophetx: {len(self.px_ready)} books current, comparing now")

    def register(self, socket_id, events):
        px.login()
        h = {"Content-Type": "application/json", "X-CFTC-Terminology": "true"}
        r = px.S.post(f"{px.BASE}/v4/mm/websocket", headers=h, timeout=20, json={
            "socket_id": socket_id, "service": "pusher", "subscriptions": [{"type": "event", "ids": events}]})
        d = r.json()
        if not r.ok: raise RuntimeError(f"register HTTP {r.status_code}: {str(d)[:200]}")
        return d.get("data", d)

    def px_update(self, m, rx):
        env = decode(m.get("data")) or {}
        payload = decode(env.get("payload")) if isinstance(env, dict) and "payload" in env else env
        if not isinstance(payload, dict): return
        info = payload.get("info") or {}
        ev_id = str(payload.get("sport_event_id") or info.get("sport_event_id") or "")
        st = self.px_info.get(ev_id)
        mid = payload.get("market_id", info.get("id"))
        if not st or str(mid) != str(st["market_id"]): return      # only the full-game moneyline
        self.px_msgs += 1
        self.px_seen_ws.add(ev_id); self.px_ready.add(ev_id)
        for sel in info.get("selections") or []:
            if not sel: continue
            comp = st["outcome_to_comp"].get(sel[0].get("outcome_id"))
            if comp: st["levels"][comp] = sel
        ts = env.get("timestamp") if isinstance(env, dict) else None
        ex = ts / 1e9 if ts and ts > 1e15 else ts / 1e3 if ts and ts > 1e11 else ts
        if ev_id in self.by_px: self.evaluate(self.by_px[ev_id], "prophetx", ex, rx)

    def find(self):
        kg, pg = [], []
        for sport, (series, _p) in config.SPORTS.items():
            try: kg += kalshi_rest.list_games(sport, series)
            except Exception as e: log(f"kalshi {sport}:", repr(e)[:100])
            try: pg += px.list_games(sport)
            except Exception as e: log(f"prophetx {sport}:", repr(e)[:100])
        pairs = match(kg, pg); now = time.time()
        lo, hi = WINDOW_H
        pairs = [(k, p, m) for k, p, m, _ in pairs if lo * 3600 <= p.start_ts - now <= hi * 3600]
        for k, p, m in pairs:
            if p.game_id not in self.px_info:
                info = px.moneyline_info(p.game_id)
                if info: self.px_info[p.game_id] = info
        pairs = [x for x in pairs if x[1].game_id in self.px_info]
        log(f"kalshi games {len(kg)}, prophetx games {len(pg)}, watching {len(pairs)} matched games with a moneyline")
        return pairs


async def main_async(a):
    load_dotenv(a.env); auth.need("KALSHI_KEY_ID"); px.login()
    s = PXStream(a, load_kalshi_key())
    k_trader = orders.Kalshi(os.environ["KALSHI_KEY_ID"], s.kalshi_key)
    if a.live and px.SANDBOX:
        raise SystemExit("--live with the ProphetX sandbox would still send REAL Kalshi orders; run sandbox without --live")
    if a.live:
        print("\n*** LIVE MODE: this will place REAL orders on Kalshi and ProphetX. ***")
        print(f"  Kalshi balance: ${k_trader.balance():.2f}")
        print(f"  limits: {px_orders.PAIRS} pair per trade, edge >= {px_orders.MIN_EDGE}, {px_orders.MAX_TRADES_PER_DAY} "
              f"trades/day, {px_orders.MAX_TRADES_PER_GAME}/game, ${px_orders.DAILY_LOSS_CAP:.2f} daily loss cap, live games only")
        if input("Type LIVE to continue: ").strip() != "LIVE":
            print("not confirmed, exiting"); return
    s.executor = px_orders.PXExecutor(k_trader, a.live, a.data_dir, log)
    log("orders:", "LIVE - real orders will be sent" if a.live else "dry run - no orders sent (use --live to trade)")
    t_end = time.time() + a.minutes * 60; tasks, current, last = [], None, 0
    try:
        while time.time() < t_end:
            if time.time() - last > REMATCH_MIN * 60:
                pairs = await asyncio.to_thread(s.find); last = time.time()
                ids = sorted(p[1].game_id for p in pairs)
                if ids != current:
                    for t in tasks: t.cancel()
                    s.pairs = pairs; current = ids
                    s.by_ticker = {sd.key: p for p in pairs for sd in p[0].sides}
                    s.by_px = {p[1].game_id: p for p in pairs}
                    tasks = [asyncio.create_task(s.kalshi()), asyncio.create_task(s.prophetx())]
            await asyncio.sleep(10)
            log(f"{len(s.pairs)} games, {len(s.open)} gaps open, {s.trades} paper trades, "
                f"messages: kalshi {s.k_msgs}, prophetx {s.px_msgs}, kalshi books live {len(s.k_live)}")
    finally:
        for t in tasks: t.cancel()
        for k in list(s.open): s.close(k, "shutdown", time.time())
        log("stopped")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--env", default=".env"); ap.add_argument("--minutes", type=float, default=600)
    ap.add_argument("--data-dir", default="data_px")
    ap.add_argument("--live", action="store_true", help="place REAL orders (asks you to type LIVE first)")
    asyncio.run(main_async(ap.parse_args()))


if __name__ == "__main__":
    main()
