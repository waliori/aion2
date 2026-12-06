"""Alert rules (pure), de-duplication and the Gotify push."""
import os
import urllib.parse
import urllib.request

k = lambda x: f"{x:,.0f}"


def evaluate(snap, cfg, hist):
    """Every condition that holds right now, as {kind, key, priority, title, message}."""
    a, name, asks, median = [], snap["name"], snap["asks"], snap["median"]
    c = cfg["alerts"]

    def add(kind, key, priority, title, message):
        a.append({"kind": kind, "key": str(key), "priority": priority, "title": title, "message": message})

    if snap["age"] is None or snap["age"] > c["stale_minutes"] * 60:
        age = "no data yet" if snap["age"] is None else f"last observation {snap['age'] / 60:.0f} min ago"
        add("health", "stale", 8, "Market data is stale", age)

    for s in snap["shopping"]:
        if s["under"]:
            add("buy", s["item"], 5, f"Buy {name(s['item'])}",
                f"{k(s['unit'])} via {s['source']}, ceiling {k(s['ceiling'])} (for {name(s['for'])})")

    floor = lambda i, m: median.get(i, {}).get(m, 0) * cfg["floor_ratio"]
    selling = {l["item_id"] for l in snap["listings"]} | {i for i, q in snap["inventory"].items() if q > 0}
    for i in selling:
        ask = asks.get(i, {}).get("server")
        if ask and ask < floor(i, "server"):
            add("hold", i, 7, f"Don't sell {name(i)}", f"lowest ask {k(ask)} is under the floor {k(floor(i, 'server'))}")
    for l in snap["listings"]:
        ask = asks.get(l["item_id"], {}).get(l["market"])
        if ask and floor(l["item_id"], l["market"]) <= ask < l["price"]:
            add("undercut", l["id"], 6, f"Undercut on {name(l['item_id'])}",
                f"your {k(l['price'])} on {l['market']}, lowest ask now {k(ask)}, floor {k(floor(l['item_id'], l['market']))}")

    for e in snap["rows"]:
        h = hist.get(e["output"])
        if not h:
            continue
        if h.get("last", 0) <= 0 < e["profit"]:
            add("opportunity", e["output"], 5, f"{e['name']} turned profitable", f"{k(e['profit'])} per attempt")
        elif h["n"] >= 12 and h["avg"] > 0 and e["profit"] > h["avg"] * (1 + c["opportunity_jump"]):
            add("opportunity", e["output"], 5, f"{e['name']} profit jumped",
                f"{k(e['profit'])} per attempt, 7-day average {k(h['avg'])}")

    for i, q in snap["inventory"].items():
        ask, med = asks.get(i, {}).get("server"), median.get(i, {}).get("server")
        if q > 0 and ask and med and ask > med * (1 + c["stock_above_median"]):
            add("stock", i, 4, f"Sell {name(i)}", f"ask {k(ask)} is {ask / med - 1:.0%} over the 7-day median {k(med)}; you hold {q}")
    return a


def digest(snap):
    name = snap["name"]
    top = [f"{e['name']}: {k(e['profit'])}/attempt, batch {e['batch']}" for e in snap["rows"][:5] if e["profit"] > 0]
    buy = [f"{name(s['item'])}: {k(s['unit'])} via {s['source']}, ceiling {k(s['ceiling'])}" for s in snap["shopping"]]
    return {"kind": "digest", "key": "daily", "priority": 3, "title": "Aion 2 market digest",
            "message": "Top recipes\n" + "\n".join(top or ["none profitable"]) + "\n\nShopping list\n" + "\n".join(buy or ["empty"])}


def push(alert):
    """POST to Gotify. False when it is not configured or the push fails; the alert stays in the log either way."""
    url, token = os.environ.get("GOTIFY_URL"), os.environ.get("GOTIFY_TOKEN")
    if not url or not token:
        return False
    data = urllib.parse.urlencode({f: alert[f] for f in ("title", "message", "priority")}).encode()
    try:
        urllib.request.urlopen(f"{url.rstrip('/')}/message?token={urllib.parse.quote(token)}", data, timeout=10)
        return True
    except OSError:
        return False


def dispatch(db, alerts, cfg, now, push=push):
    """Log and push each alert, unless the same condition already fired within the de-dup window."""
    since = now - cfg["alerts"]["dedupe_hours"] * 3600
    fired = []
    for al in alerts:
        if db.execute("SELECT 1 FROM alerts WHERE kind = ? AND key = ? AND at > ?", (al["kind"], al["key"], since)).fetchone():
            continue
        db.execute("INSERT INTO alerts (at, kind, key, priority, title, message, sent) VALUES (?, ?, ?, ?, ?, ?, ?)",
                   (now, al["kind"], al["key"], al["priority"], al["title"], al["message"], int(push(al))))
        fired.append(al)
    return fired
