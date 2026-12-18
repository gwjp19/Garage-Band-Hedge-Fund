"""First look at Gemini Predictions vs Kalshi: what's listed on both, and where prices differ."""
import gc, argparse, collections, csv, math, os, time
import requests
from .match import similarity, words, num

GEMINI = "https://api.gemini.com/v1/prediction-markets"
KALSHI = "https://api.elections.kalshi.com/trade-api/v2"
FEE_RATE = 0.07                 # same taker formula on both exchanges
MAX_EXPIRY_GAP_DAYS = 3
DAILY_EXPIRY_GAP_HOURS = 18
DAILY = {"weather", "crypto", "commodities", "climate", "financials"}
PRICE_EXPIRY_GAP_HOURS = 1
PRICE = {"crypto", "commodities", "financials"}   # so it has to be the one settling at the same time
SYN = {"btc": "bitcoin", "eth": "ethereum", "sol": "solana", "xrp": "ripple", "doge": "dogecoin", "wti": "oil",
       "jan": "january", "feb": "february", "mar": "march", "apr": "april", "jun": "june", "jul": "july",
       "aug": "august", "sep": "september", "sept": "september", "oct": "october", "nov": "november", "dec": "december",
       "nyc": "new york", "la": "los angeles", "temp": "temperature", "high": "highest", "max": "highest"}
RARE_SHARE = 0.02
EVENT_MATCH_MIN = 0.45          # title similarity needed to pair two events
CONTRACT_MATCH_MIN = 0.5
S = requests.Session()
GAP_COLS = ["round", "ts_utc", "category", "gemini_event", "kalshi_event", "gemini_contract", "kalshi_market",
            "contract_match", "buy_yes_on", "yes_price", "no_price", "gemini_fee", "kalshi_fee", "profit_per_contract",
            "gemini_symbol", "kalshi_ticker", "gemini_expiry", "kalshi_close", "days_to_close",
            "book_yes_price", "book_yes_size", "book_no_price", "book_no_size", "book_profit", "book_note"]
BOOK_CHECK_FROM = 0.02


def get(url, params=None, tries=5):
    for i in range(tries):
        try: r = S.get(url, params=params, timeout=30)
        except requests.RequestException: time.sleep(1 + i); continue
        if r.status_code == 429: time.sleep(2 + 3 * i); continue
        if r.status_code >= 400: return None
        return r.json()
    return None


def fee(p): return math.ceil(round(FEE_RATE * p * (1 - p) * 100, 6)) / 100


def ts(x):
    try: return time.mktime(time.strptime(str(x)[:19], "%Y-%m-%dT%H:%M:%S")) - time.timezone
    except (ValueError, TypeError): return None


def gemini_events():
    out, off = [], 0
    while True:
        d = get(f"{GEMINI}/events", {"status": "active", "limit": 500, "offset": off}) or {}
        page = d.get("data") or []
        for e in page:
            out.append(e)
            out += [c for c in (e.get("events") or []) if isinstance(c, dict)]      # child events (same game, other markets)
        total = (d.get("pagination") or {}).get("total") or 0
        off += len(page)
        if not page or off >= total:
            seen, uniq = set(), []
            for e in out:                                   # child events can also appear at the top level
                key = e.get("ticker") or e.get("id")
                if key in seen: continue
                seen.add(key); uniq.append(e)
            return uniq
        time.sleep(0.2)


def gemini_quote(c):
    """(cost to buy YES, cost to buy NO) for one Gemini contract, from its prices object."""
    p = c.get("prices") or {}
    buy = p.get("buy") or {}
    yes, no = num(buy.get("yes")), num(buy.get("no"))
    if yes is None: yes = num(p.get("bestAsk"))
    if no is None and num(p.get("bestBid")) is not None: no = round(1 - num(p["bestBid"]), 4)
    ok = lambda x: x if x is not None and 0 < x < 1 else None
    return ok(yes), ok(no)


EV_KEEP = ("title", "sub_title", "strike_date", "event_ticker", "category")
MK_KEEP = ("ticker", "yes_sub_title", "subtitle", "title", "status", "close_time",
           "yes_ask", "yes_ask_dollars", "yes_bid", "yes_bid_dollars")


def kalshi_events():
    """All open Kalshi events, keeping only the few fields the comparison uses (the full objects for ~20,000 events with every market inside them don't fit in the server's memory)."""
    out, cursor = [], None
    while True:
        p = {"status": "open", "limit": 200, "with_nested_markets": "true"}
        if cursor: p["cursor"] = cursor
        d = get(f"{KALSHI}/events", p) or {}
        for e in d.get("events") or []:
            slim = {k: e.get(k) for k in EV_KEEP}
            slim["markets"] = [{k: m.get(k) for k in MK_KEEP if m.get(k) is not None} for m in e.get("markets") or []]
            out.append(slim)
        cursor = d.get("cursor"); del d
        if not cursor: return out
        time.sleep(0.15)


def kalshi_quote(m):
    def px(k):
        v = num(m.get(k + "_dollars"))
        if v is None and m.get(k) is not None: v = num(m.get(k)) / 100
        return v
    ya, yb = px("yes_ask"), px("yes_bid")
    yes = ya if ya and 0 < ya < 1 else None
    no = round(1 - yb, 4) if yb and 0 < yb < 1 else None
    return yes, no


def event_text(title, sub=""): return f"{title} {sub}".strip()


def ew(t):
    """Title words for event matching, with common abbreviations spelled out (BTC -> bitcoin, Dec -> december)."""
    out = set()
    for w in words(t):
        out |= set(SYN.get(w, w).split())
    return out


def esim(a, b, rare):
    wa, wb = ew(a), ew(b)
    if not wa or not wb: return 0.0
    if (wa ^ wb) & rare: return 0.0          # a city/team/coin on one side only: different question
    return len(wa & wb) / len(wa | wb)


def match_events(gem, kal):
    """Pair each Gemini event with its most similar Kalshi event (word index keeps this fast)."""
    index = collections.defaultdict(set)
    ktext = [event_text(e.get("title", ""), e.get("sub_title", "")) for e in kal]
    df = collections.Counter()
    for t in ktext + [g.get("title", "") for g in gem]: df.update(ew(t))
    n = len(ktext) + len(gem)
    rare = {w for w, c in df.items() if c / n < RARE_SHARE and len(w) >= 4 and w.isalpha()}   # names, not "pm"/"edt"
    for i, t in enumerate(ktext):
        for w in ew(t):
            if len(w) > 2 and not w.isdigit(): index[w].add(i)
    pairs = []
    for g in gem:
        gt = g.get("title", "")
        cand = collections.Counter()
        for w in ew(gt):
            for i in index.get(w, ()): cand[i] += 1
        best, bs, bd = None, 0.0, None
        cat = str(g.get("category", "")).lower()
        gap = (PRICE_EXPIRY_GAP_HOURS * 3600 if cat in PRICE else
               DAILY_EXPIRY_GAP_HOURS * 3600 if cat in DAILY else MAX_EXPIRY_GAP_DAYS * 86400)
        for i, _ in cand.most_common(60):
            s = esim(gt, ktext[i], rare)
            ge, ke = ts(g.get("expiryDate")), ts(kal[i].get("strike_date") or (kal[i].get("markets") or [{}])[0].get("close_time"))
            if not (ge and ke) or abs(ge - ke) > gap: continue
            d = abs(ge - ke)
            if s > bs or (s == bs and bd is not None and d < bd):     # ties (e.g. hourly crypto events): closest end time
                best, bs, bd = i, s, d
        if best is not None and bs >= EVENT_MATCH_MIN: pairs.append((g, kal[best], round(bs, 2)))
    return pairs


def contract_name(c): return c.get("label") or c.get("abbreviatedName") or ""


def kalshi_name(m): return m.get("yes_sub_title") or m.get("subtitle") or m.get("title") or ""


def compare_pair(g, k, rnd, now):
    gcs = [c for c in g.get("contracts") or [] if c.get("marketState", "open") == "open"]
    kms = [m for m in k.get("markets") or [] if m.get("status") in (None, "active", "open")]
    rows, pair_rows = [], []
    gcs = list({(c.get("instrumentSymbol") or c.get("id") or id(c)): c for c in gcs}.values())
    for c in gcs:
        if not kms: break
        if len(gcs) == 1 and len(kms) == 1: m, s = kms[0], 1.0                   # single-question events
        else:
            m = max(kms, key=lambda x: similarity(contract_name(c), kalshi_name(x)))
            s = similarity(contract_name(c), kalshi_name(m))
            if s < CONTRACT_MATCH_MIN: continue
        pair_rows.append({"category": g.get("category"), "gemini_event": g.get("title"), "kalshi_event": k.get("title"),
                          "gemini_contract": contract_name(c), "kalshi_market": kalshi_name(m), "contract_match": round(s, 2),
                          "gemini_symbol": c.get("instrumentSymbol"), "kalshi_ticker": m.get("ticker")})
        gy, gn = gemini_quote(c); ky, kn = kalshi_quote(m)
        exp = [t for t in (ts(c.get("expiryDate") or g.get("expiryDate")), ts(m.get("close_time"))) if t]
        days = round((max(exp) - time.time()) / 86400, 1) if exp else ""
        for on, yp, np_, gf_side in (("gemini", gy, kn, "yes"), ("kalshi", ky, gn, "no")):
            if yp is None or np_ is None: continue
            gfee = fee(yp) if gf_side == "yes" else fee(np_)
            kfee = fee(np_) if gf_side == "yes" else fee(yp)
            rows.append({"round": rnd, "ts_utc": now, **{k_: pair_rows[-1][k_] for k_ in
                         ("category", "gemini_event", "kalshi_event", "gemini_contract", "kalshi_market", "contract_match",
                          "gemini_symbol", "kalshi_ticker")},
                         "buy_yes_on": on, "yes_price": yp, "no_price": np_, "gemini_fee": gfee, "kalshi_fee": kfee,
                         "profit_per_contract": round(1 - yp - np_ - gfee - kfee, 4),
                         "gemini_expiry": c.get("expiryDate") or g.get("expiryDate"), "kalshi_close": m.get("close_time"),
                         "days_to_close": days})
    return rows, pair_rows


def gemini_book(symbol):
    """Best YES bid/ask with sizes from Gemini's public order book (same /v1/book endpoint as its other markets)."""
    d = get(f"https://api.gemini.com/v1/book/{symbol}", {"limit_bids": 5, "limit_asks": 5})
    if not isinstance(d, dict): return None
    lv = lambda side: [(num(x.get("price")), num(x.get("amount"))) for x in d.get(side) or [] if num(x.get("price"))]
    bids, asks = lv("bids"), lv("asks")
    return (max(bids) if bids else None, min(asks) if asks else None)


def kalshi_book(ticker):
    kb = (get(f"{KALSHI}/markets/{ticker}/orderbook") or {}).get("orderbook_fp") or {}
    yb = [(float(a), float(b)) for a, b in kb.get("yes_dollars") or []]
    nb = [(float(a), float(b)) for a, b in kb.get("no_dollars") or []]
    yes_ask = (round(1 - max(nb)[0], 4), max(nb)[1]) if nb else None      # YES ask = 1 - best NO bid
    no_ask = (round(1 - max(yb)[0], 4), max(yb)[1]) if yb else None
    return yes_ask, no_ask


def book_check(r):
    """Re-price a gap from the real books: YES side and NO side, with the size available at each."""
    gb = gemini_book(r["gemini_symbol"]); ky, kn = kalshi_book(r["kalshi_ticker"])
    if gb is None: r["book_note"] = "no Gemini book"; return
    gbid, gask = gb
    g_yes = (gask[0], gask[1]) if gask else None
    g_no = (round(1 - gbid[0], 4), gbid[1]) if gbid else None
    yes, no = (g_yes, kn) if r["buy_yes_on"] == "gemini" else (ky, g_no)
    if not yes or not no:
        empty = [n for n, x in (("Gemini" if r["buy_yes_on"] == "gemini" else "Kalshi", yes),
                                ("Kalshi" if r["buy_yes_on"] == "gemini" else "Gemini", no)) if not x]
        r["book_note"] = " and ".join(empty) + " has no orders on that side"; return
    r.update(book_yes_price=yes[0], book_yes_size=yes[1], book_no_price=no[0], book_no_size=no[1],
             book_profit=round(1 - yes[0] - no[0] - fee(yes[0]) - fee(no[0]), 4))


def survey(gem, pairs, path):
    by = collections.defaultdict(lambda: {"events": 0, "contracts": 0, "volume": 0.0, "liquidity": 0.0, "matched": 0, "ex": []})
    matched_ids = {id(g) for g, _, _ in pairs}
    for g in gem:
        b = by[g.get("category") or "?"]
        b["events"] += 1; b["contracts"] += len(g.get("contracts") or [])
        b["volume"] += num(g.get("volume")) or 0; b["liquidity"] += num(g.get("liquidity")) or 0
        if id(g) in matched_ids: b["matched"] += 1
        if len(b["ex"]) < 4: b["ex"].append(g.get("title", "")[:70])
    lines = [f"Gemini active events: {len(gem)}, matched to a Kalshi event: {len(pairs)}", ""]
    for cat, b in sorted(by.items(), key=lambda x: -x[1]["events"]):
        lines.append(f"{cat:14s} {b['events']:5d} events {b['contracts']:6d} contracts  matched {b['matched']:4d}   "
                     f"volume ${b['volume']:,.0f}  liquidity ${b['liquidity']:,.0f}")
        for t in b["ex"]: lines.append(f"      e.g. {t}")
    open(path, "w").write("\n".join(lines) + "\n")
    print("\n".join(lines[:40]))


def repeats(gaps_path, out_path, edge=0.01):
    seen = collections.defaultdict(lambda: {"rounds": set(), "hits": [], "row": None})
    for r in csv.DictReader(open(gaps_path)):
        k = (r["gemini_symbol"], r["kalshi_ticker"], r["buy_yes_on"])
        seen[k]["rounds"].add(r["round"]); seen[k]["row"] = r
        p = num(r["profit_per_contract"])
        if p is not None and p >= edge: seen[k]["hits"].append(p)
    out = []
    for (gs, kt, on), d in seen.items():
        if not d["hits"]: continue
        r = d["row"]
        out.append({"gemini_symbol": gs, "kalshi_ticker": kt, "buy_yes_on": on, "category": r["category"],
                    "gemini_contract": r["gemini_contract"], "kalshi_market": r["kalshi_market"], "contract_match": r["contract_match"],
                    "rounds_seen": len(d["rounds"]), "rounds_with_gap": len(d["hits"]),
                    "best_profit": max(d["hits"]), "median_profit": sorted(d["hits"])[len(d["hits"]) // 2],
                    "days_to_close": r["days_to_close"]})
    out.sort(key=lambda x: (-x["rounds_with_gap"], -x["median_profit"]))
    with open(out_path, "w", newline="") as f:
        if out:
            w = csv.DictWriter(f, fieldnames=list(out[0])); w.writeheader(); w.writerows(out)
    return out


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--out", default="gemini"); ap.add_argument("--rounds", type=int, default=1)
    ap.add_argument("--every", type=int, default=900)
    a = ap.parse_args(); os.makedirs(a.out, exist_ok=True)
    gaps_path = os.path.join(a.out, "gaps.csv"); new = not os.path.exists(gaps_path)
    for rnd in range(1, a.rounds + 1):
        t0 = time.time(); now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        gem = gemini_events(); print(f"round {rnd}: {len(gem)} Gemini events", flush=True)
        kal = kalshi_events(); print(f"round {rnd}: {len(kal)} Kalshi events", flush=True)
        pairs = match_events(gem, kal)
        rows, prow = [], []
        for g, k, s in pairs:
            r, p = compare_pair(g, k, rnd, now); rows += r
            for x in p: x["event_match"] = s
            prow += p
        if rnd == 1:
            survey(gem, pairs, os.path.join(a.out, "survey.txt"))
            with open(os.path.join(a.out, "pairs.csv"), "w", newline="") as f:
                if prow:
                    w = csv.DictWriter(f, fieldnames=list(prow[0])); w.writeheader(); w.writerows(prow)
        for r in rows:
            if r["profit_per_contract"] >= BOOK_CHECK_FROM:
                try: book_check(r)
                except Exception as e: r["book_note"] = "book check failed " + repr(e)[:60]
        with open(gaps_path, "a", newline="") as f:
            w = csv.DictWriter(f, fieldnames=GAP_COLS, extrasaction="ignore")
            if new: w.writeheader(); new = False
            w.writerows(rows)
        pos = sorted([r for r in rows if r["profit_per_contract"] > 0], key=lambda r: -r["profit_per_contract"])
        print(f"\nround {rnd}: {len(pairs)} matched events, {len(rows)} comparisons, {len(pos)} gaps after fees, "
              f"{sum(r['profit_per_contract'] >= 0.02 for r in pos)} at 2c+  ({time.time() - t0:.0f} s)")
        for r in pos[:12]:
            print(f"  {r['profit_per_contract'] * 100:5.1f}c  [{r['category']}] YES on {r['buy_yes_on']} @ {r['yes_price']:.2f} "
                  f"+ NO @ {r['no_price']:.2f}  match {r['contract_match']}   REAL BOOKS: "
                  + (f"{r['book_profit'] * 100:.1f}c, {r['book_yes_size']:.0f} x {r['book_no_size']:.0f} contracts"
                     if r.get("book_profit") not in (None, "") else (r.get("book_note") or "not checked")) + "\n"
                  f"         Gemini: {r['gemini_event'][:55]} / {r['gemini_contract'][:25]}\n"
                  f"         Kalshi: {r['kalshi_event'][:55]} / {r['kalshi_market'][:25]}")
        rep = repeats(gaps_path, os.path.join(a.out, "repeat_gaps.csv"))
        print(f"  pairings with a 1c+ gap so far: {len(rep)}, in 3+ rounds: {sum(x['rounds_with_gap'] >= 3 for x in rep)}")
        del gem, kal, pairs, rows, prow; gc.collect()              # free this round's data before sleeping
        if rnd < a.rounds: time.sleep(max(0, a.every - (time.time() - t0)))
    print(f"\nresults in {a.out}/")


if __name__ == "__main__":
    main()
