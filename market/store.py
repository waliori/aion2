"""SQLite storage. Bronze: raw responses. Silver: price observations. Gold: profit per recipe over time."""
import json
import sqlite3
import statistics
import time

import econ

SCHEMA = """
PRAGMA journal_mode = WAL;
CREATE TABLE IF NOT EXISTS raw (endpoint TEXT, fetched_at REAL, body TEXT);
CREATE TABLE IF NOT EXISTS obs (item_id INT, market TEXT, observed_at REAL, price REAL, listings INT,
                                PRIMARY KEY (item_id, market, observed_at));
CREATE INDEX IF NOT EXISTS obs_at ON obs (observed_at);
CREATE TABLE IF NOT EXISTS items (item_id INT PRIMARY KEY, name TEXT, grade TEXT, grp TEXT, icon TEXT);
CREATE TABLE IF NOT EXISTS recipes (output INT, profession TEXT, mastery INT, output_qty INT, combo REAL, ingredients TEXT);
CREATE TABLE IF NOT EXISTS npc (item_id INT PRIMARY KEY, price REAL);
CREATE TABLE IF NOT EXISTS profit (output INT, at REAL, profit REAL);
CREATE TABLE IF NOT EXISTS alerts (id INTEGER PRIMARY KEY, at REAL, kind TEXT, key TEXT, priority INT,
                                   title TEXT, message TEXT, sent INT, item_id INT, hidden INT DEFAULT 0);
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS inventory (item_id INT PRIMARY KEY, qty INT, status TEXT DEFAULT 'sell');  -- sell | keep | bound
CREATE TABLE IF NOT EXISTS listings (id INTEGER PRIMARY KEY, item_id INT, qty INT, price REAL, market TEXT);
CREATE TABLE IF NOT EXISTS ledger (id INTEGER PRIMARY KEY, at REAL, kind TEXT, item_id INT, qty INT,
                                   amount REAL, note TEXT);   -- Kinah in (+) and out (-)
CREATE TABLE IF NOT EXISTS game_avg (item_id INT, market TEXT, price REAL, at REAL,
                                     PRIMARY KEY (item_id, market));  -- the game's 28-day average, typed in
CREATE TABLE IF NOT EXISTS craft_log (id INTEGER PRIMARY KEY, at REAL, attempts INT, successes INT,
                                      combos INT, combo_successes INT);
"""
WEEK = 7 * 86400


def connect(path):
    db = sqlite3.connect(path, timeout=30)
    db.row_factory = sqlite3.Row
    db.executescript(SCHEMA)
    if "icon" not in {r[1] for r in db.execute("PRAGMA table_info(items)")}:     # databases made before icons
        db.execute("ALTER TABLE items ADD COLUMN icon TEXT")
    if "status" not in {r[1] for r in db.execute("PRAGMA table_info(inventory)")}:  # before sell / keep / bound
        db.execute("ALTER TABLE inventory ADD COLUMN status TEXT DEFAULT 'sell'")
        db.commit()
    if "hidden" not in {r[1] for r in db.execute("PRAGMA table_info(alerts)")}:  # before alerts could be deleted
        db.execute("ALTER TABLE alerts ADD COLUMN item_id INT")
        db.execute("ALTER TABLE alerts ADD COLUMN hidden INT DEFAULT 0")
        db.execute("""UPDATE alerts SET item_id = CAST(key AS INT)
                      WHERE kind IN ('buy', 'hold', 'stock', 'opportunity') AND key GLOB '[0-9]*'""")
        db.commit()
    return db


def get_meta(db, key, default=None):
    r = db.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
    return r[0] if r else default


def set_meta(db, key, value):
    db.execute("INSERT OR REPLACE INTO meta VALUES (?, ?)", (key, str(value)))


def put_raw(db, endpoint, body, now):
    db.execute("INSERT INTO raw VALUES (?, ?, ?)", (endpoint, now, json.dumps(body)))
    db.execute("DELETE FROM raw WHERE fetched_at < ?", (now - WEEK,))   # ponytail: bronze kept 7 days only


def put_items(db, items):
    db.executemany("""INSERT INTO items VALUES (?, ?, ?, ?, ?) ON CONFLICT (item_id) DO UPDATE SET
        name = excluded.name, grade = COALESCE(excluded.grade, grade), grp = COALESCE(excluded.grp, grp),
        icon = COALESCE(excluded.icon, icon)""", items)


def missing_icons(db, folder, limit):
    """[(item, icon path)] whose picture is not in folder yet."""
    rows = db.execute("SELECT item_id, icon FROM items WHERE icon LIKE '/%' ORDER BY item_id")
    return [(i, p) for i, p in rows if not (folder / f"{i}.webp").exists()][:limit]


def put_obs(db, obs, now):
    db.executemany("INSERT OR IGNORE INTO obs VALUES (?, ?, ?, ?, ?)", obs)
    # ponytail: silver kept 30 days; archive instead if longer trends are wanted
    db.execute("DELETE FROM obs WHERE observed_at < ?", (now - 30 * 86400,))


def put_crafting(db, recipes, npc):
    db.execute("DELETE FROM recipes")
    db.executemany("INSERT INTO recipes VALUES (:output, :profession, :mastery, :output_qty, :combo, :ing)",
                   [{**r, "ing": json.dumps(r["ingredients"])} for r in recipes])
    db.execute("DELETE FROM npc")
    db.executemany("INSERT INTO npc VALUES (?, ?)", npc.items())


def craftable(db, cfg):
    """{output: Recipe} for what the player's professions allow.
    ponytail: one recipe per output, the last one read wins; rank alternatives if the game has any."""
    out = {}
    for r in db.execute("SELECT * FROM recipes"):
        if r["mastery"] <= cfg["professions"].get(r["profession"], -1):
            out[r["output"]] = econ.Recipe(r["output"], tuple(map(tuple, json.loads(r["ingredients"]))),
                                           r["output_qty"], r["combo"], r["profession"], r["mastery"])
    return out


def snapshot(db, cfg, now=None):
    """Everything the pages and the alerts need, computed from what is stored."""
    now = now or time.time()
    items = {r["item_id"]: r for r in db.execute("SELECT * FROM items")}
    name = lambda i: items[i]["name"] if i in items else f"#{i}"
    asks, seen, last = {}, {}, None
    for r in db.execute("SELECT item_id, market, price, MAX(observed_at) AS at FROM obs GROUP BY item_id, market"):
        asks.setdefault(r["item_id"], {})[r["market"]] = r["price"]
        seen[r["item_id"], r["market"]] = r["at"]
        last = max(last or 0, r["at"])
    series = {}
    for r in db.execute("SELECT * FROM obs WHERE observed_at >= ? ORDER BY observed_at", (now - WEEK,)):
        series.setdefault((r["item_id"], r["market"]), []).append(r)
    ask_median, sales = {}, {}
    for (i, m), rows in series.items():
        ask_median.setdefault(i, {})[m] = statistics.median(r["price"] for r in rows)
        sales.setdefault(i, {})[m] = econ.probable_sales([(r["price"], r["listings"]) for r in rows])
    game = {}
    for r in db.execute("SELECT * FROM game_avg"):
        game.setdefault(r["item_id"], {})[r["market"]] = r["price"]
    # median = the reference sale price: floors, alerts and the pages read it; src says where it comes from
    median, src, value, capped = {}, {}, {}, set()
    for i in ask_median.keys() | game.keys():
        for m in ("server", "world"):
            ref, s = econ.reference(game.get(i, {}).get(m), sales.get(i, {}).get(m, (None, 0)),
                                    ask_median.get(i, {}).get(m), cfg["min_probable_sales"])
            if ref:
                median.setdefault(i, {})[m], src.setdefault(i, {})[m] = ref, s
                ask = asks.get(i, {}).get(m)
                v = min(ref, ask) if ask else ref                               # today's drops count in the ranking
                world = asks.get(i, {}).get("world")
                if m == "server" and world and world * cfg["world_cap"] < v:
                    v = world * cfg["world_cap"]        # above that, buyers on the server take the World Market's
                    capped.add(i)
                value.setdefault(i, {})[m] = v
    demand = lambda i: econ.daily_demand([(r["observed_at"], r["listings"]) for r in series.get((i, "server"), [])])

    npc = {r["item_id"]: r["price"] for r in db.execute("SELECT * FROM npc")}
    recipes = craftable(db, cfg)
    made = {r["output"] for r in db.execute("SELECT output FROM recipes")}
    odyle, odyle_from = {}, {}                      # grade -> cheapest Odyle ask, and the (item, market) behind it
    for i, it in items.items():
        if it["name"].split()[-1] == "Odyle" and it["grade"]:     # Odyle, Fine Odyle...; not Odyle Wings
            for m, p in asks.get(i, {}).items():
                if p < odyle.get(it["grade"], float("inf")):
                    odyle[it["grade"]], odyle_from[it["grade"]] = p, (i, m)
    plain = {}                                      # buy sources without Odyle transmutation
    for i in asks.keys() | npc.keys():
        plain[i] = dict(asks.get(i, {}))
        if i in npc:
            plain[i]["npc"] = npc[i]
    use_odyle = cfg["transmutation"]["odyle_to_same_grade_any_material"] and get_meta(db, "use_odyle", "1") == "1"
    buy = {i: dict(b) for i, b in plain.items()}
    for i, b in buy.items():
        # ponytail: "material" = not crafted, not NPC-sold, not an Odyle; narrow it with the item group once known
        if (use_odyle and "npc" not in b and i in items and i not in made
                and "odyle" not in items[i]["name"].lower() and items[i]["grade"] in odyle):
            b["odyle"] = odyle[items[i]["grade"]]

    log = dict(db.execute("""SELECT COALESCE(SUM(attempts), 0) attempts, COALESCE(SUM(successes), 0) successes,
        COALESCE(SUM(combos), 0) combos, COALESCE(SUM(combo_successes), 0) combo_successes FROM craft_log""").fetchone())
    craft = econ.measured_craft(cfg["craft"], log, cfg["craft_log_min_n"])
    market = econ.Market({**cfg, "craft": craft}, recipes, buy, value)
    no_odyle = econ.Market({**cfg, "craft": craft}, recipes, plain, value)

    listings = [dict(r) for r in db.execute("SELECT * FROM listings")]
    inv = {r["item_id"]: dict(r) for r in db.execute("SELECT * FROM inventory")}
    inventory = {i: r["qty"] for i, r in inv.items()}                    # all of it: bound items still craft
    for_sale = {i: r["qty"] for i, r in inv.items() if r["status"] == "sell"}
    listed = {}
    for l in listings:
        listed[l["item_id"]] = listed.get(l["item_id"], 0) + l["qty"]

    rows = []
    for out in recipes:
        e = market.econ(out)
        if e:
            d = demand(out)
            stock = for_sale.get(out, 0) + listed.get(out, 0)           # what will sell before a new craft does
            days = cfg["batch_days"]
            batch = max(0, round(d * cfg["batch_share"] * days - stock)) if e["profit"] > 0 else 0
            p = no_odyle.econ(out)
            m, ref = e["market"], median.get(out, {}).get(e["market"])
            am, sm = ask_median.get(out, {}).get(m), sales.get(out, {}).get(m, (None, 0))
            e.update(median=ref, floor=ref * cfg["floor_ratio"], src=src[out][m], ask_median=am, sales=sm,
                     # probable sales and listed prices tell different stories: neither is a safe price
                     unreliable=bool(sm[0] and am and abs(sm[0] - am) / am > cfg["unreliable_gap"]),
                     # sold on the server, but valued at the World Market's lowest ask + the margin buyers accept
                     world_cap=m == "server" and out in capped)
            rows.append({**e, "name": name(out), "ask": asks.get(out, {}).get(e["market"]), "demand": d, "batch": batch,
                         "stock": stock, "stock_first": e["profit"] > 0 and stock > d * days,
                         # what the market takes a day, whatever is in stock, so stock does not move the ranking
                         "profit_day": e["profit"] / e["expected"] * round(d * cfg["batch_share"]) if e["profit"] > 0 else 0,
                         # Odyle somewhere in the tree, inputs included: the crafted item may come out bound
                         "odyle": p is None or p["cost"] > e["cost"] + 0.5, "cost_plain": p and p["cost"]})
    rows.sort(key=lambda e: (-e["profit_day"], -e["profit"]))
    ranked = [e for e in rows if e["demand"] >= cfg["min_daily_sales"]]
    sold = [e for e in ranked if e["batch"] > 0]    # what buy alerts, the digest and the shopping list work from
    shopping = market.shopping(sold)
    for s in shopping:                              # when the price behind each line was seen
        behind = odyle_from.get(items[s["item"]]["grade"]) if s["source"] == "odyle" and s["item"] in items else (s["item"], s["source"])
        s["seen_at"] = behind and seen.get(behind)

    for l in listings:
        mine = {m["price"] for m in listings if m["item_id"] == l["item_id"] and m["market"] == l["market"]}
        l["ask"] = asks.get(l["item_id"], {}).get(l["market"])
        l["relist"] = econ.relist_price(l["ask"], l["price"], mine, median.get(l["item_id"], {}).get(l["market"], 0) * cfg["floor_ratio"])
    reserved = reserve(market, sold, inventory)
    return {
        "now": now, "age": None if last is None else now - last, "name": name, "asks": asks, "median": median,
        "ask_median": ask_median, "sales": sales, "src": src, "game": game,
        "rows": rows, "ranked": ranked, "sold": sold, "use_odyle": use_odyle, "crafted": set(recipes),
        "by_output": {e["output"]: e for e in rows}, "shopping": shopping,
        "reserved": reserved, "slots": slots(cfg, for_sale, reserved, listings, asks, median, demand, name),
        "cross": econ.cross_market(asks, cfg["fees"], cfg["cross_market_threshold"]),
        "craft": craft, "log": log, "series": series,
        "inventory": inventory, "for_sale": for_sale, "status": {i: r["status"] for i, r in inv.items()},
        "listings": listings,
    }


def reserve(market, sold, inventory):
    """{item: units held that the planned crafts (each recipe's batch) will use}.
    A held intermediate is used first; what it cannot cover is reserved from its own inputs."""
    left, out = dict(inventory), {}

    def walk(recipe, attempts, path):
        for item, q in recipe.ingredients:
            units = q * attempts
            take = min(units, left.get(item, 0))
            if take:
                left[item] -= take
                out[item] = out.get(item, 0) + take
            sub = market.recipes.get(item)
            if units > take and sub and item not in path and (c := market.cost(item)) and c.source == "craft":
                walk(sub, (units - take) / market.expected(sub), path + (item,))

    for e in sold:
        walk(market.recipes[e["output"]], e["batch"] / e["expected"], (e["output"],))
    return {i: round(u) for i, u in out.items() if round(u)}


def slots(cfg, inventory, reserved, listings, asks, median, demand, name):
    """Held items ranked by Kina kept per listing, and the next ones to list in the free slots.
    ponytail: a listing holds one day of sales (server demand, World included), so it should clear; tune with real fills."""
    fees, s = cfg["fees"], cfg["slots"]
    used = {m: sum(l["market"] == m for l in listings) for m in ("server", "world")}
    free = {"server": max(s["server"] - used["server"], 0), "world": max(s["world_per_day"] - used["world"], 0)}
    keep = {"server": fees["server_sell_keep"], "world": fees["world_sell_keep"]}
    opts = []
    for i, owned in inventory.items():
        held = owned - reserved.get(i, 0)           # what the planned crafts need is not for sale
        d = demand(i)
        qty = min(held, max(1, min(s["max_units"], round(d * s["demand_share"]))))
        for m in ("server", "world"):
            ask, floor = asks.get(i, {}).get(m), median.get(i, {}).get(m, 0) * cfg["floor_ratio"]
            if held > 0 and ask:
                price = ask - 1
                opts.append({"item": i, "name": name(i), "market": m, "held": held, "owned": owned,
                             "reserved": reserved.get(i, 0), "qty": qty, "price": price,
                             "floor": floor, "under": bool(floor) and price < floor, "demand": d,
                             "net": qty * price * keep[m], "next": False})
    opts.sort(key=lambda o: -o["net"])
    taken = set()
    for o in opts:                                  # greedy: best listing first, one listing per item
        if not o["under"] and free[o["market"]] and o["item"] not in taken:
            o["next"], free[o["market"]] = True, free[o["market"]] - 1
            taken.add(o["item"])
    best = {}
    for o in opts:                                  # one row per item: its chosen market, else its best one
        if o["item"] not in best or (o["next"] and not best[o["item"]]["next"]):
            best[o["item"]] = o
    return {"rows": sorted(best.values(), key=lambda o: (not o["next"], -o["net"])), "used": used,
            "free": {"server": max(s["server"] - used["server"], 0), "world": max(s["world_per_day"] - used["world"], 0)}}


def move_stock(db, item, delta):
    """Add delta units to the inventory (negative takes them out, never below 0). -> units actually moved."""
    row = db.execute("SELECT qty FROM inventory WHERE item_id = ?", (item,)).fetchone()
    held = row["qty"] if row else 0
    new = max(held + delta, 0)
    if new == 0:
        db.execute("DELETE FROM inventory WHERE item_id = ?", (item,))
    elif row:
        db.execute("UPDATE inventory SET qty = ? WHERE item_id = ?", (new, item))
    else:
        db.execute("INSERT INTO inventory (item_id, qty) VALUES (?, ?)", (item, new))
    return new - held


LEDGER_KINDS = ("start", "sale", "fee", "buy", "npc", "other")


def book(db, kind, amount, item=None, qty=None, note="", at=None):
    db.execute("INSERT INTO ledger (at, kind, item_id, qty, amount, note) VALUES (?, ?, ?, ?, ?, ?)",
               (at or time.time(), kind, item, qty, amount, note))


def kinah(db):
    """Balance and totals from the ledger; the balance counts from the last "start" entry."""
    rows = [dict(r) for r in db.execute("SELECT * FROM ledger ORDER BY at DESC, id DESC")]
    start = next((r for r in rows if r["kind"] == "start"), None)
    since = [r for r in rows if start is None or (r["at"], r["id"]) >= (start["at"], start["id"])]
    total = {k: sum(r["amount"] for r in since if r["kind"] == k) for k in LEDGER_KINDS}
    return {"rows": rows, "start": start, "total": total, "balance": sum(r["amount"] for r in since),
            "net": sum(r["amount"] for r in since if r["kind"] != "start")}


def profit_history(db, now):
    """{output: {"avg": 7-day average profit, "n": samples, "last": latest profit}}"""
    out = {}
    for r in db.execute("SELECT output, AVG(profit) avg, COUNT(*) n FROM profit WHERE at >= ? GROUP BY output", (now - WEEK,)):
        out[r["output"]] = {"avg": r["avg"], "n": r["n"]}
    for r in db.execute("SELECT output, profit, MAX(at) FROM profit GROUP BY output"):
        out.setdefault(r["output"], {"avg": 0, "n": 0})["last"] = r["profit"]
    return out


def save_profits(db, rows, now):
    db.executemany("INSERT INTO profit VALUES (?, ?, ?)", [(e["output"], now, e["profit"]) for e in rows])
    db.execute("DELETE FROM profit WHERE at < ?", (now - 2 * WEEK,))
