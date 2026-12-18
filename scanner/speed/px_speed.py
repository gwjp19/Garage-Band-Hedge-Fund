"""ProphetX order speed test: places small orders that cannot fill, times them, cancels them."""
import argparse, asyncio, csv, json, os, statistics, time, uuid
import websockets
from dotenv import load_dotenv
from ..venues import prophetx as px
from ..venues.prophetx import decode, log

PRICE = 25000           # top of the ProphetX price ladder
QUANTITY = 1.0
CANCEL_RETRY_S = 0.05
CANCEL_GIVE_UP_S = 15.0
FIELDS = ["round", "event_id", "phase", "strike_id", "external_id", "order_id", "submit_http", "submit_ms",
          "submit_status", "cancel_ok_ms", "cancel_attempts", "cancel_last_http", "cancel_last_error",
          "ws_first_event_ms", "ws_open_ms", "ws_final_ms", "ws_final_status"]

H = {"Content-Type": "application/json", "X-CFTC-Terminology": "true"}


def post(path, body):
    t0 = time.perf_counter()
    r = px.S.post(px.BASE + path, json=body, headers=H, timeout=10)
    ms = (time.perf_counter() - t0) * 1000
    try: d = r.json()
    except ValueError: d = {"raw": r.text[:300]}
    return r.status_code, d, round(ms, 1)


def pick_event(want):
    """A live game if there is one (the delay that matters is in-play), else the next one to start."""
    best = None
    for sport in ("nba", "cbb", "nhl", "nfl"):
        for g in px.list_games(sport):
            if want and g.game_id != want: continue
            live = g.start_ts <= time.time()
            key = (0 if live else 1, abs(g.start_ts - time.time()))
            if best is None or key < best[0]: best = (key, g, live)
    if not best: raise SystemExit("no ProphetX game found" + (f" with event id {want}" if want else ""))
    return best[1], best[2]


class Test:
    def __init__(self, a):
        self.a = a; os.makedirs(a.data_dir, exist_ok=True)
        self.evlog = open(os.path.join(a.data_dir, "px_speed_events.log"), "a")
        self.ws_times = {}          # order id or external id -> list of (time, status)

    def note(self, what, obj):
        self.evlog.write(json.dumps({"t": time.time(), "what": what, "data": obj})[:4000] + "\n"); self.evlog.flush()

    async def listen(self, event_id, ready):
        cfg = px.get("/websocket/connection-config"); cfg = cfg.get("data", cfg)
        url = f"wss://{cfg['ws_host']}/app/{cfg['key']}?protocol=7&client=gbhf&version=1.0"
        async with websockets.connect(url, ping_interval=None, max_size=None) as ws:
            sid = None
            while sid is None:
                m = json.loads(await ws.recv())
                if m.get("event") == "pusher:connection_established": sid = decode(m.get("data"))["socket_id"]
            st, d, _ = await asyncio.to_thread(post, "/v4/mm/websocket", {
                "socket_id": sid, "service": "pusher", "subscriptions": [{"type": "event", "ids": [event_id]}]})
            reg = d.get("data", d)
            await ws.send(json.dumps({"event": "pusher:signin", "data": reg["authenticated"]}))
            for ch in reg.get("authorized_channel") or []:
                await ws.send(json.dumps({"event": "pusher:subscribe", "data": {"auth": ch["auth"], "channel": ch["channel_name"]}}))
            ready.set()
            async for raw in ws:
                rx = time.time(); m = json.loads(raw); ev = m.get("event", "")
                if ev == "pusher:ping": await ws.send(json.dumps({"event": "pusher:pong", "data": {}})); continue
                if ev.endswith("market_selections") or "subscription_succeeded" in ev: continue
                env = decode(m.get("data")) or {}
                body = decode(env.get("payload")) if isinstance(env, dict) and "payload" in env else env
                self.note("ws " + ev, {"channel": m.get("channel"), "envelope": {k: v for k, v in env.items() if k != "payload"}
                                       if isinstance(env, dict) else None, "body": body})
                for o in walk(body):
                    keys = [str(o.get(k)) for k in ("id", "order_id", "external_id") if o.get(k) is not None]
                    if keys and o.get("status") is not None:
                        for k in keys: self.ws_times.setdefault(k, []).append((rx, str(o["status"])))

    def one_round(self, n, game, live, strike):
        ext = "gbhf-speed-" + uuid.uuid4().hex[:16]
        row = {"round": n, "event_id": game.game_id, "phase": "live" if live else "pre-game", "strike_id": strike,
               "external_id": ext}
        t0 = time.time()
        st, d, ms = post("/v4/mm/submit_order", {"external_id": ext, "strike_id": strike, "price": PRICE,
                                                 "quantity": QUANTITY, "order_strategy": "ALO"})
        if n == 1: self.note("submit response", {"http": st, "body": d})
        order = ((d.get("data") or {}).get("order")) or {}
        oid = order.get("order_id") or order.get("id")    # the live API returns "order_id" (docs say "id")
        order["id"] = oid
        row.update(submit_http=st, submit_ms=ms, submit_status=order.get("status"), order_id=oid)
        if st >= 300 or not oid:
            log(f"round {n}: submit failed HTTP {st}: {str(d)[:200]}"); self.note("submit failed", {"http": st, "body": d})
            return row
        if str(order.get("status")).lower() == "wiped":   # ALO order crossed the book: price read the other way round
            log(f"round {n}: order wiped on submit ({ms:.0f} ms) - ProphetX reads +{PRICE} as crossing; nothing traded")
            row["cancel_ok_ms"] = ""; return row
        tries, last_st, last_err = 0, None, ""
        while time.time() - t0 < CANCEL_GIVE_UP_S:
            tries += 1
            cst, cd, _ = post("/v4/mm/cancel_order", {"external_id": ext, "order_id": order["id"]})
            last_st = cst; last_err = str((cd.get("error") or cd.get("message") or cd.get("code") or ""))[:80] if cst >= 300 else ""
            if n == 1 and tries <= 3: self.note(f"cancel response {tries}", {"http": cst, "body": cd})
            done = cst < 300 or "wiped" in str(cd).lower() or ("not_found" in str(cd).lower() and tries > 1)
            if done:
                row["cancel_ok_ms"] = round((time.time() - t0) * 1000, 1); break
            time.sleep(CANCEL_RETRY_S)
        row.update(cancel_attempts=tries, cancel_last_http=last_st, cancel_last_error=last_err)
        if "cancel_ok_ms" not in row:
            log(f"!!! round {n}: could not cancel order {order['id']} ({ext}) - cancel it in the ProphetX app")
        time.sleep(2.0)   # give the websocket time to report
        seen = self.ws_times.get(str(order["id"]), []) + self.ws_times.get(ext, [])
        seen.sort()
        if seen:
            row["ws_first_event_ms"] = round((seen[0][0] - t0) * 1000, 1)
            opened = [t for t, s in seen if s.lower() == "open"]
            if opened: row["ws_open_ms"] = round((opened[0] - t0) * 1000, 1)
            row["ws_final_ms"] = round((seen[-1][0] - t0) * 1000, 1); row["ws_final_status"] = seen[-1][1]
        log(f"round {n}: submit {ms:.0f} ms ({row['submit_status']}), cancel ok after "
            f"{row.get('cancel_ok_ms', 'NEVER')} ms / {tries} tries, websocket: "
            + (", ".join(f"{s} @{(t - t0) * 1000:.0f}ms" for t, s in seen) if seen else "nothing seen"))
        return row


def walk(x):
    if isinstance(x, dict):
        yield x
        for v in x.values(): yield from walk(v)
    elif isinstance(x, list):
        for v in x: yield from walk(v)


def cleanup(a):
    """Cancel every order this test ever submitted (ids taken from px_speed_events.log)."""
    seen = {}
    for line in open(os.path.join(a.data_dir, "px_speed_events.log")):
        try: rec = json.loads(line)
        except ValueError: continue
        o = (((rec.get("data") or {}).get("body") or {}).get("data") or {}).get("order") or {}
        oid = o.get("order_id") or o.get("id")
        if oid and o.get("external_id"): seen[oid] = o["external_id"]
    log(f"canceling {len(seen)} test orders")
    for oid, ext in seen.items():
        st, d, ms = post("/v4/mm/cancel_order", {"external_id": ext, "order_id": oid})
        log(f"  {oid}: HTTP {st} {str(d)[:150]}")
        time.sleep(1.0)


async def main_async(a):
    load_dotenv(a.env); px.login()
    if a.cleanup: return cleanup(a)
    game, live = pick_event(a.event)
    info = px.moneyline_info(game.game_id)
    if not info: raise SystemExit(f"no moneyline on ProphetX event {game.game_id}")
    side = next(iter(info["levels"].values()))
    strike = side[0].get("strike_id")
    if px.SANDBOX: log("*** ProphetX SANDBOX (demo money) ***")
    log(f"testing on {' vs '.join(s.name for s in game.sides)} (event {game.game_id}, {'live' if live else 'pre-game'}), "
        f"strike {strike} = {side[0].get('name')}, price +{PRICE}, quantity {QUANTITY}, ALO")
    t = Test(a)
    ready = asyncio.Event()
    listener = asyncio.create_task(t.listen(game.game_id, ready))
    try: await asyncio.wait_for(ready.wait(), 20)
    except asyncio.TimeoutError: log("websocket did not connect; timing the REST calls only")
    rows = []
    for n in range(1, a.rounds + 1):
        rows.append(await asyncio.to_thread(t.one_round, n, game, live, strike))
        await asyncio.sleep(a.gap)
    listener.cancel()
    path = os.path.join(a.data_dir, "px_speed.csv"); new = not os.path.exists(path)
    with open(path, "a", newline="") as f:
        w = csv.DictWriter(f, fieldnames=FIELDS, extrasaction="ignore")
        if new: w.writeheader()
        w.writerows(rows)

    def med(k):
        v = [float(r[k]) for r in rows if r.get(k) not in (None, "")]
        return f"median {statistics.median(v):.0f} ms (min {min(v):.0f}, max {max(v):.0f}, n={len(v)})" if v else "none"
    log("submit (HTTP round trip):", med("submit_ms"))
    log("cancel accepted (≈ post-placement delay):", med("cancel_ok_ms"))
    log("websocket 'open' seen:", med("ws_open_ms"))
    log(f"results in {path}; raw messages in {os.path.join(a.data_dir, 'px_speed_events.log')}")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--env", default=".env")
    ap.add_argument("--rounds", type=int, default=10)
    ap.add_argument("--gap", type=float, default=3.0, help="seconds between rounds (low rate limit on new keys)")
    ap.add_argument("--event", help="ProphetX event id to test on (default: a live game, else the next one)")
    ap.add_argument("--data-dir", default="data_pxspeed")
    ap.add_argument("--cleanup", action="store_true", help="cancel all orders an earlier run left open, then stop")
    ap.add_argument("--yes", action="store_true", help="required: this places (and cancels) real orders")
    a = ap.parse_args()
    if not a.yes and not a.cleanup: raise SystemExit("This places real ProphetX orders (unfillable, canceled right away). Add --yes to run.")
    asyncio.run(main_async(a))


if __name__ == "__main__":
    main()
