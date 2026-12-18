"""Gemini Predictions speed test: how long your orders take to reach Gemini's book, and to come off it."""
import argparse, base64, csv, hashlib, hmac, json, os, statistics, threading, time
import requests
from dotenv import load_dotenv

API = "https://api.gemini.com"
PRICE, QTY, N_DEFAULT = "0.01", "1", 6
MIN_ASK = 0.10
LOG, OUT = "gemini_speed_orders.log", "gemini_speed.csv"
S = requests.Session()


class Gemini:
    def __init__(self, key, secret):
        self.key, self.secret = key, secret.encode(); self.lock = threading.Lock(); self.last = 0

    def private(self, path, method="POST", **fields):
        with self.lock:                                    # nonces must increase: one request at a time
            nonce = max(int(time.time() * 1000), self.last + 1); self.last = nonce
            payload = base64.b64encode(json.dumps({"request": path, "nonce": nonce, **fields}).encode())
            sig = hmac.new(self.secret, payload, hashlib.sha384).hexdigest()
            h = {"Content-Type": "text/plain", "Content-Length": "0", "Cache-Control": "no-cache",
                 "X-GEMINI-APIKEY": self.key, "X-GEMINI-PAYLOAD": payload.decode(), "X-GEMINI-SIGNATURE": sig}
            t = time.time(); r = S.request(method, API + path, headers=h, timeout=10); ms = round((time.time() - t) * 1000, 1)
        try: d = r.json()
        except ValueError: d = {"text": r.text[:300]}
        return r.status_code, d, ms

    def order(self, symbol, tif="good-til-cancel", moc=True):
        f = {"symbol": symbol, "orderType": "limit", "side": "buy", "quantity": QTY, "price": PRICE,
             "outcome": "yes", "timeInForce": tif}
        if moc: f["makerOrCancel"] = True
        return self.private("/v1/prediction-markets/order", **f)

    def cancel(self, oid): return self.private("/v1/prediction-markets/order/cancel", orderId=int(oid))
    def active(self, symbol=None):
        return self.private("/v1/prediction-markets/orders/active", **({"symbol": symbol} if symbol else {}), limit=100)


def book(symbol):
    r = S.get(f"{API}/v1/book/{symbol}", params={"limit_bids": 0, "limit_asks": 0}, timeout=10)
    d = r.json() if r.ok else {}
    lv = lambda side: {round(float(x["price"]), 4): float(x["amount"]) for x in d.get(side) or []}
    return lv("bids"), lv("asks")


class Feed:
    """Gemini's public market-data websocket for one symbol: the live size bid at PRICE, and when it changed (our receive time and Gemini's own timestamp)."""
    def __init__(self, symbol):
        from websockets.sync.client import connect
        self.qty, self.events, self.ready = None, [], threading.Event()
        self.ws = connect(f"wss://api.gemini.com/v1/marketdata/{symbol}?bids=true&offers=false&trades=false", max_size=None)
        threading.Thread(target=self.run, daemon=True).start()
        if not self.ready.wait(10): raise SystemExit("Gemini market-data websocket sent no book in 10 s")

    def run(self):
        try:
            for raw in self.ws:
                rx = time.time(); m = json.loads(raw)
                for e in m.get("events") or []:
                    if e.get("type") != "change" or e.get("side") != "bid": continue
                    if abs(float(e["price"]) - float(PRICE)) > 1e-9:
                        if e.get("reason") == "initial" and self.qty is None: pass
                        continue
                    self.qty = float(e["remaining"])
                    self.events.append((rx, (m.get("timestampms") or 0) / 1000, self.qty, e.get("reason")))
                if self.qty is None and m.get("type") == "update": self.qty = 0.0   # nothing bid at PRICE yet
                self.ready.set()
        except Exception: pass

    def wait_for(self, cond, since, timeout=5.0):
        """First change after `since` where cond(qty) holds: (receive ms, Gemini-timestamp ms), both from `since`."""
        end = time.time() + timeout
        while time.time() < end:
            for rx, ex, q, why in list(self.events):
                if rx >= since and cond(q):
                    return round((rx - since) * 1000, 1), (round((ex - since) * 1000, 1) if ex else "")
            time.sleep(0.002)
        return None, None


def pick_symbol():
    d = S.get(f"{API}/v1/prediction-markets/events", params={"status": "active", "limit": 500}, timeout=20).json()
    best = None
    for e in d.get("data") or d.get("events") or []:
        for c in e.get("contracts") or []:
            sym = c.get("instrumentSymbol")
            if not sym or c.get("marketState", "open") != "open": continue
            ask = ((c.get("prices") or {}).get("bestAsk"))
            try: ask = float(ask)
            except (TypeError, ValueError): continue
            if ask >= 0.30 and (best is None or abs(ask - 0.5) < abs(best[1] - 0.5)): best = (sym, ask)
    return best[0] if best else None


def wait_until(cond, timeout=5.0):
    t = time.time()
    while time.time() - t < timeout:
        if cond(): return round((time.time() - t) * 1000, 1)
        time.sleep(0.01)
    return None


def heartbeat(g, stop):
    while not stop.is_set():
        code, d, _ = g.private("/v1/heartbeat")
        if code >= 300: g.active()                          # any private call also counts as a heartbeat
        stop.wait(15)


def cleanup(g):
    code, d, _ = g.active()
    orders = (d or {}).get("orders") or [] if isinstance(d, dict) else []
    ours = [o for o in orders if str(o.get("price")) in (PRICE, "0.0100", "0.01") and str(o.get("side")) == "buy"]
    print(f"active orders: {len(orders)}, from this test (buy at {PRICE}): {len(ours)}")
    for o in ours:
        c, r, ms = g.cancel(o["orderId"]); print(f"  cancel {o['orderId']} ({o.get('symbol')}): HTTP {c} {str(r)[:120]}")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--env", default=".env"); ap.add_argument("--symbol"); ap.add_argument("-n", type=int, default=N_DEFAULT)
    ap.add_argument("--yes", action="store_true", help="confirm sending real (unfillable) orders")
    ap.add_argument("--cleanup", action="store_true")
    a = ap.parse_args(); load_dotenv(a.env)
    missing = [k for k in ("GEMINI_API_KEY", "GEMINI_API_SECRET") if not os.environ.get(k)]
    if missing: raise SystemExit(f"missing {', '.join(missing)}: copy .env.example to .env and fill them in")
    g = Gemini(os.environ["GEMINI_API_KEY"], os.environ["GEMINI_API_SECRET"])
    if not a.yes: raise SystemExit("this sends real orders (unfillable, canceled right away); add --yes to run")
    stop = threading.Event(); threading.Thread(target=heartbeat, args=(g, stop), daemon=True).start()
    try:
        if a.cleanup: cleanup(g); return
        code, d, ms = g.private("/v1/prediction-markets/terms/status", method="GET")
        print(f"terms status: HTTP {code} {str(d)[:150]}  ({ms} ms)")
        sym = a.symbol or pick_symbol()
        if not sym: raise SystemExit("couldn't find a market to test on; pass --symbol")
        bids, asks = book(sym)
        if not asks or min(asks) < MIN_ASK:
            raise SystemExit(f"refusing {sym}: cheapest YES offer is {min(asks) if asks else 'none'}; pick one above {MIN_ASK}")
        feed = Feed(sym)
        print(f"testing on {sym}: cheapest YES offer {min(asks)}, already bid at {PRICE}: {feed.qty}\n")
        rows = []
        for i in range(a.n):
            row = {"n": i + 1, "symbol": sym}
            c, r, ms = g.order(sym, tif="fill-or-kill", moc=False)
            row["fok_ms"] = ms; row["fok_result"] = f"{c} {r.get('status') if isinstance(r, dict) else ''}"
            # resting path
            before = feed.qty or 0.0; t = time.time()
            c, r, ms = g.order(sym); row.update(submit_ms=ms, submit_status=f"{c} {r.get('status', r) if isinstance(r, dict) else r}")
            oid = r.get("orderId") if isinstance(r, dict) else None
            with open(LOG, "a") as f: f.write(json.dumps({"t": time.time(), "symbol": sym, "orderId": oid, "resp": r})[:800] + "\n")
            if not oid:
                print(f"#{i + 1}: order not accepted: HTTP {c} {str(r)[:200]}"); rows.append(row); break
            vis, vis_ex = feed.wait_for(lambda q: q >= before + float(QTY) - 1e-9, t)
            row["visible_ms"] = vis if vis is not None else "not seen in 5 s"; row["booked_gemini_ms"] = vis_ex
            t = time.time(); c, r2, ms = g.cancel(oid); row.update(cancel_ms=ms, cancel_status=f"{c} {str(r2)[:60]}")
            gone, gone_ex = feed.wait_for(lambda q: q <= before + 1e-9, t)
            row["gone_ms"] = gone if gone is not None else "still there after 5 s"; row["removed_gemini_ms"] = gone_ex
            print(f"#{i + 1}: fill-or-kill {row['fok_ms']} ms | order answered {row['submit_ms']} ms, booked (Gemini clock) "
                  f"{row['booked_gemini_ms']} ms, seen on feed {row['visible_ms']} ms | cancel answered {row['cancel_ms']} ms, "
                  f"removed {row['removed_gemini_ms']} ms, seen {row['gone_ms']} ms")
            rows.append(row); time.sleep(0.5)
        new = not os.path.exists(OUT)
        with open(OUT, "a", newline="") as f:
            w = csv.DictWriter(f, fieldnames=["n", "symbol", "fok_ms", "fok_result", "submit_ms", "submit_status", "visible_ms",
                                              "booked_gemini_ms", "cancel_ms", "cancel_status", "gone_ms", "removed_gemini_ms"], extrasaction="ignore")
            if new: w.writeheader()
            w.writerows(rows)
        print()
        for k in ("fok_ms", "submit_ms", "booked_gemini_ms", "visible_ms", "cancel_ms", "removed_gemini_ms", "gone_ms"):
            v = [x[k] for x in rows if isinstance(x.get(k), (int, float))]
            if v: print(f"{k:11s} median {statistics.median(v):7.1f} ms   fastest {min(v):7.1f}   slowest {max(v):7.1f}")
        cleanup(g)                                           # make sure nothing is left open
    finally:
        stop.set()


if __name__ == "__main__":
    main()
