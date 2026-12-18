"""How close is this machine to Kalshi and Polymarket US?"""
import argparse, http.client, json, os, random, ssl, statistics, time

KALSHI = "api.elections.kalshi.com"
POLY = "gateway.polymarket.us"


def connect(host, args):
    ctx = ssl.create_default_context(cafile=args.cafile) if args.cafile else ssl.create_default_context()
    if args.proxy:
        ph, pp = args.proxy.split(":")
        c = http.client.HTTPSConnection(ph, int(pp), context=ctx, timeout=15)
        c.set_tunnel(host, 443)
    else:
        c = http.client.HTTPSConnection(host, 443, context=ctx, timeout=15)
    return c


def get(conn, path):
    t = time.perf_counter()
    conn.request("GET", path, headers={"User-Agent": "latency-test", "Accept-Encoding": "identity"})
    r = conn.getresponse(); body = r.read()
    ms = (time.perf_counter() - t) * 1000
    cache = r.getheader("x-cache") or r.getheader("cf-cache-status") or ""
    return ms, r.status, cache, body


def pick_markets(k, p):
    _, _, _, b = get(k, "/trade-api/v2/markets?status=open&limit=1&series_ticker=KXNCAAMBGAME")
    ms = json.loads(b).get("markets") or []
    if not ms:
        _, _, _, b = get(k, "/trade-api/v2/markets?status=open&limit=1")
        ms = json.loads(b)["markets"]
    _, _, _, b = get(p, "/v1/markets?limit=1&closed=false&marketTypes=moneyline")
    return ms[0]["ticker"], json.loads(b)["markets"][0]["slug"]


def summary(name, xs, caches):
    xs = sorted(xs); q = lambda f: xs[min(len(xs) - 1, int(f * len(xs)))]
    hit = sum(1 for c in caches if "hit" in c.lower())
    print(f"  {name:15} min {xs[0]:6.1f}  p10 {q(.1):6.1f}  median {statistics.median(xs):6.1f}  "
          f"p90 {q(.9):6.1f}  worst {xs[-1]:6.1f} ms   (cache hits: {hit}/{len(xs)}, should be 0)")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--label", default=os.uname().nodename, help="name for this location, e.g. aws-us-east-1")
    ap.add_argument("-n", type=int, default=60, help="requests per exchange (default 60)")
    ap.add_argument("--proxy", help=argparse.SUPPRESS)
    ap.add_argument("--cafile", help=argparse.SUPPRESS)
    args = ap.parse_args()

    k, p = connect(KALSHI, args), connect(POLY, args)
    ticker, slug = pick_markets(k, p)
    for _ in range(3):                                   # warm up: open the connections, TLS, etc.
        get(k, f"/trade-api/v2/markets/{ticker}/orderbook")
        get(p, f"/v1/markets/{slug}/book?nc={random.getrandbits(48)}")

    kt, kc, pt, pc = [], [], [], []
    for _ in range(args.n):
        ms, st, c, _ = get(k, f"/trade-api/v2/markets/{ticker}/orderbook")
        if st == 200: kt.append(ms); kc.append(c)
        ms, st, c, _ = get(p, f"/v1/markets/{slug}/book?nc={random.getrandbits(48)}")
        if st == 200: pt.append(ms); pc.append(c)
        time.sleep(0.2)                                  # stay far below both rate limits

    print(f"\n{args.label}  ({time.strftime('%Y-%m-%d %H:%M')}, {args.n} requests each)")
    summary("Kalshi", kt, kc)
    summary("Polymarket US", pt, pc)
    print("  Each number is a full round trip (there and back) plus the exchange's own processing time.\n")


if __name__ == "__main__":
    main()
