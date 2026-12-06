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
CREATE TABLE IF NOT EXISTS items (item_id INT PRIMARY KEY, name TEXT, grade TEXT, grp TEXT);
CREATE TABLE IF NOT EXISTS recipes (output INT, profession TEXT, mastery INT, output_qty INT, combo REAL, ingredients TEXT);
CREATE TABLE IF NOT EXISTS npc (item_id INT PRIMARY KEY, price REAL);
CREATE TABLE IF NOT EXISTS profit (output INT, at REAL, profit REAL);
CREATE TABLE IF NOT EXISTS alerts (id INTEGER PRIMARY KEY, at REAL, kind TEXT, key TEXT, priority INT,
                                   title TEXT, message TEXT, sent INT);
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS inventory (item_id INT PRIMARY KEY, qty INT);
CREATE TABLE IF NOT EXISTS listings (id INTEGER PRIMARY KEY, item_id INT, qty INT, price REAL, market TEXT);
CREATE TABLE IF NOT EXISTS craft_log (id INTEGER PRIMARY KEY, at REAL, attempts INT, successes INT,
                                      combos INT, combo_successes INT);
"""
WEEK = 7 * 86400


def connect(path):
    db = sqlite3.connect(path)
    db.row_factory = sqlite3.Row
    db.executescript(SCHEMA)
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
    db.executemany("""INSERT INTO items VALUES (?, ?, ?, ?) ON CONFLICT (item_id) DO UPDATE SET
        name = excluded.name, grade = COALESCE(excluded.grade, grade), grp = COALESCE(excluded.grp, grp)""", items)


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
    asks, last = {}, None
    for r in db.execute("SELECT item_id, market, price, MAX(observed_at) AS at FROM obs GROUP BY item_id, market"):
        asks.setdefault(r["item_id"], {})[r["market"]] = r["price"]
        last = max(last or 0, r["at"])
    series = {}
    for r in db.execute("SELECT * FROM obs WHERE observed_at >= ? ORDER BY observed_at", (now - WEEK,)):
        series.setdefault((r["item_id"], r["market"]), []).append(r)
    median = {}
    for (i, m), rows in series.items():
        median.setdefault(i, {})[m] = statistics.median(r["price"] for r in rows)
    demand = lambda i: econ.daily_demand([(r["observed_at"], r["listings"]) for r in series.get((i, "server"), [])])

    npc = {r["item_id"]: r["price"] for r in db.execute("SELECT * FROM npc")}
    recipes = craftable(db, cfg)
    made = {r["output"] for r in db.execute("SELECT output FROM recipes")}
    odyle = {}                                      # grade -> cheapest Odyle ask
    for i, it in items.items():
        if "odyle" in it["name"].lower() and it["grade"] and asks.get(i):
            odyle[it["grade"]] = min(odyle.get(it["grade"], float("inf")), *asks[i].values())
    buy = {}
    for i in asks.keys() | npc.keys():
        buy[i] = dict(asks.get(i, {}))
        if i in npc:
            buy[i]["npc"] = npc[i]
        # ponytail: "material" = not crafted, not NPC-sold, not an Odyle; narrow it with the item group once known
        elif (cfg["transmutation"]["odyle_to_same_grade_any_material"] and i in items and i not in made
              and "odyle" not in items[i]["name"].lower() and items[i]["grade"] in odyle):
            buy[i]["odyle"] = odyle[items[i]["grade"]]

    log = dict(db.execute("""SELECT COALESCE(SUM(attempts), 0) attempts, COALESCE(SUM(successes), 0) successes,
        COALESCE(SUM(combos), 0) combos, COALESCE(SUM(combo_successes), 0) combo_successes FROM craft_log""").fetchone())
    craft = econ.measured_craft(cfg["craft"], log, cfg["craft_log_min_n"])
    market = econ.Market({**cfg, "craft": craft}, recipes, buy, median)

    rows = []
    for out in recipes:
        e = market.econ(out)
        if e:
            d = demand(out)
            rows.append({**e, "name": name(out), "ask": asks.get(out, {}).get(e["market"]),
                         "demand": d, "batch": round(d * cfg["batch_share"])})
    rows.sort(key=lambda e: -e["profit"])
    return {
        "now": now, "age": None if last is None else now - last, "name": name, "asks": asks, "median": median,
        "rows": rows, "by_output": {e["output"]: e for e in rows}, "shopping": market.shopping(rows),
        "cross": econ.cross_market(asks, cfg["fees"], cfg["cross_market_threshold"]),
        "craft": craft, "log": log, "series": series,
        "inventory": {r["item_id"]: r["qty"] for r in db.execute("SELECT * FROM inventory")},
        "listings": [dict(r) for r in db.execute("SELECT * FROM listings")],
    }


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
