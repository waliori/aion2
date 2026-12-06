"""Alert rules (pure), de-duplication and the Gotify push."""
import os
import urllib.parse
import urllib.request

k = lambda x: f"{x:,.0f}"


def evaluate(snap, cfg, hist):
    """Every condition that holds right now, as {kind, key, priority, title, message}."""
    a, name, asks, median = [], snap["name"], snap["asks"], snap["median"]
    c = cfg["alerts"]

    def add(kind, key, priority, title, message, item=None):
        a.append({"kind": kind, "key": str(key), "priority": priority, "title": title, "message": message, "item": item})

    if snap["age"] is None or snap["age"] > c["stale_minutes"] * 60:
        age = "no data yet" if snap["age"] is None else f"last observation {snap['age'] / 60:.0f} min ago"
        add("health", "stale", 8, "Market data is stale", age)

    for s in snap["shopping"]:
        age = s.get("seen_at") and (snap["now"] - s["seen_at"]) / 60
        if s["under"] and age is not None and age <= c["buy_max_age_minutes"]:
            alert = {"kind": "buy", "key": str(s["item"]), "item": s["item"], "priority": 5, "title": f"Buy {name(s['item'])}",
                     "message": f"{k(s['unit'])} via {s['source']}, seen {age:.0f} min ago, ceiling {k(s['ceiling'])} (for {name(s['for'])})",
                     "depth": (s["item"], s["unit"]) if s["source"] == "server" else None}
            a.append(alert)

    floor = lambda i, m: median.get(i, {}).get(m, 0) * cfg["floor_ratio"]
    # what the player sells: listed items, and held items they craft; raw materials held for crafting are not
    selling = {l["item_id"] for l in snap["listings"]} | {i for i, q in snap["for_sale"].items() if q > 0 and i in snap["crafted"]}
    for i in selling:
        ask = asks.get(i, {}).get("server")
        if ask and ask < floor(i, "server"):
            add("hold", i, 7, f"Don't sell {name(i)}", f"lowest ask {k(ask)} is under the floor {k(floor(i, 'server'))}", i)
    for l in snap["listings"]:
        if l["relist"] and not l["relist"][1]:          # under the floor, the hold alert speaks instead
            add("undercut", l["id"], 6, f"Relist {name(l['item_id'])} at {k(l['relist'][0])}",
                f"your {k(l['price'])} on {l['market']}, lowest ask now {k(l['ask'])}, floor {k(floor(l['item_id'], l['market']))}",
                l["item_id"])

    for e in snap["sold"]:
        h = hist.get(e["output"])
        if not h:
            continue
        if h.get("last", 0) <= 0 < e["profit"]:
            add("opportunity", e["output"], 5, f"{e['name']} turned profitable", f"{k(e['profit'])} per attempt", e["output"])
        elif h["n"] >= 12 and h["avg"] > 0 and e["profit"] > h["avg"] * (1 + c["opportunity_jump"]):
            add("opportunity", e["output"], 5, f"{e['name']} profit jumped",
                f"{k(e['profit'])} per attempt, 7-day average {k(h['avg'])}", e["output"])

    for i, q in snap["for_sale"].items():          # kept and bound items are not for sale
        ask, med = asks.get(i, {}).get("server"), median.get(i, {}).get("server")
        if q > 0 and ask and med and ask > med * (1 + c["stock_above_median"]):
            add("stock", i, 4, f"Sell {name(i)}", f"ask {k(ask)} is {ask / med - 1:.0%} over the reference price {k(med)}; you hold {q}", i)
    return a


def digest(snap):
    name = snap["name"]
    top = [f"{e['name']}: {k(e['profit_day'])}/day, batch {e['batch']}" for e in snap["sold"][:5]]
    buy = [f"{name(s['item'])}: {k(s['unit'])} via {s['source']}, ceiling {k(s['ceiling'])}" for s in snap["shopping"]]
    return {"kind": "digest", "key": "daily", "priority": 3, "title": "Aion 2 market digest",
            "message": "Top recipes\n" + "\n".join(top or ["none profitable"]) + "\n\nShopping list\n" + "\n".join(buy or ["empty"])}


def push(alert):
    """POST to Gotify. False when it is not configured or the push fails; the alert stays in the log either way."""
    url, token = os.environ.get("GOTIFY_URL"), os.environ.get("GOTIFY_TOKEN")
    if not url or not token:
        return False
    data = urllib.parse.urlencode({f: alert[f] for f in ("title", "message", "priority")}).encode()
    # Cloudflare in front of Gotify refuses Python's default User-Agent (error 1010)
    req = urllib.request.Request(f"{url.rstrip('/')}/message?token={urllib.parse.quote(token)}", data,
                                 headers={"User-Agent": "aion2-market/0.1"})
    try:
        urllib.request.urlopen(req, timeout=10)
        return True
    except OSError:
        return False


def dispatch(db, alerts, cfg, now, push=push, enrich=None):
    """Log and push each alert, unless the same condition already fired within the de-dup window.
    enrich(alert) -> alert runs only on alerts that will fire, so it may cost a request."""
    since = now - cfg["alerts"]["dedupe_hours"] * 3600
    fired = []
    for al in alerts:
        if db.execute("SELECT 1 FROM alerts WHERE kind = ? AND key = ? AND at > ?", (al["kind"], al["key"], since)).fetchone():
            continue
        if enrich:
            al = enrich(al)
        db.execute("INSERT INTO alerts (at, kind, key, priority, title, message, sent, item_id) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                   (now, al["kind"], al["key"], al["priority"], al["title"], al["message"], int(push(al)), al.get("item")))
        fired.append(al)
    return fired
