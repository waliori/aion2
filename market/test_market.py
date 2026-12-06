"""Run: python test_market.py   (or pytest). Standard library only."""
import math
import sqlite3

import alerts
import econ
import fixtures
import poll
import source
import store

CFG = econ.load_config()
NOW = 1_796_500_000.0   # a fixed clock
near = lambda a, b, tol=1e-6: math.isclose(a, b, rel_tol=tol, abs_tol=tol)

# The spec's worked example, as normalized data.
ARIA, TARGENA, F_ARIA, F_TARGENA, BOTTLE, PRO_BOTTLE, HEAL, WIND, SUP_WIND, SUP_HEAL = range(1, 11)
BUY = {ARIA: {"server": 3300}, TARGENA: {"server": 550, "world": 600}, F_ARIA: {"server": 3574},
       F_TARGENA: {"server": 218}, BOTTLE: {"npc": 400}, PRO_BOTTLE: {"npc": 1200}, HEAL: {"npc": 630},
       WIND: {"server": 13200}}
MEDIAN = {WIND: {"server": 13200}, SUP_WIND: {"server": 52950}, SUP_HEAL: {"server": 18495}}
RECIPES = {
    WIND: econ.Recipe(WIND, ((ARIA, 1), (TARGENA, 1), (BOTTLE, 1))),
    SUP_WIND: econ.Recipe(SUP_WIND, ((WIND, 2), (F_ARIA, 1), (F_TARGENA, 1), (PRO_BOTTLE, 1))),
    SUP_HEAL: econ.Recipe(SUP_HEAL, ((HEAL, 1), (F_TARGENA, 1), (PRO_BOTTLE, 1))),
}
market = lambda **over: econ.Market({**CFG, **over}, RECIPES, BUY, MEDIAN)


def test_expected_items():
    c = CFG["craft"]
    assert near(econ.expected_items(c), 0.90)                    # pessimistic combo is neutral at 50%
    assert near(econ.expected_items({**c, "combo_fail_loses_item": False}), 0.9 * (0.75 + 0.25 * 1.5))
    assert near(econ.expected_items(c, trigger=0), 0.90)
    assert near(econ.expected_items({**c, "combo_success": 1.0}, trigger=0.30), 0.9 * 1.30)


def test_fees_and_sell_value():
    m = econ.Market(CFG, {}, {}, {1: {"server": 1000, "world": 1100}, 2: {"server": 1000, "world": 1200}})
    assert m.sell(1) == (880.0, "server")                        # 1100 x 0.78 = 858 loses
    assert m.sell(2) == (936.0, "world")                         # 1200 x 0.78 = 936 wins
    assert m.sell(3) is None


def test_reference_numbers():
    m = market()
    wind, sup, heal = m.econ(WIND), m.econ(SUP_WIND), m.econ(SUP_HEAL)
    assert near(wind["profit"], 6204.4) and near(heal["profit"], 12600.04)     # spec: ~6.2k, ~12.6k
    assert abs(sup["profit"] - 27500) < 100                                    # spec: ~27.5k crafting own Wind Serum
    assert near(heal["breakeven"], (630 + 218 + 1200) / 0.9 / 0.88)
    assert near(heal["floor"], 18495 * 0.85)
    assert near(heal["profit_tradable"], heal["profit"] + 630 + 1200)          # NPC inputs cost bound Kina


def test_recursive_cost():
    m = market()
    c = m.cost(WIND)
    assert c.source == "craft" and near(c.total, 4250 / 0.9)                   # cheaper to craft than 13,200
    assert near(c.npc, 400 / 0.9)
    dear = econ.Market(CFG, RECIPES, {**BUY, ARIA: {"server": 30000}}, MEDIAN)
    assert dear.cost(WIND).source == "server"                                  # now cheaper to buy
    wind = next(i for i in m.econ(SUP_WIND)["inputs"] if i["item"] == WIND)
    # uplift: crafting the Superior instead of selling the two Wind Serums raw
    assert near(wind["uplift"], 0.9 * 52950 * 0.88 - (3574 + 218 + 1200) - 2 * 13200 * 0.88)


def test_cycle_and_missing_price():
    loop = {1: econ.Recipe(1, ((2, 1),)), 2: econ.Recipe(2, ((1, 1),))}
    m = econ.Market(CFG, loop, {1: {"server": 100}, 2: {"server": 500}}, {1: {"server": 900}})
    assert near(m.cost(2).total, 100 / 0.9) and m.cost(2).source == "craft"    # 2 from 1; 1 is bought, no loop
    assert econ.Market(CFG, loop, {}, {1: {"server": 900}}).econ(1) is None    # nothing priced, nothing computed


def test_buy_ceiling():
    m = market()
    e = m.econ(SUP_HEAL)
    ceiling = next(i for i in e["inputs"] if i["item"] == F_TARGENA)["ceiling"]
    at = econ.Market(CFG, RECIPES, {**BUY, F_TARGENA: {"server": ceiling}}, MEDIAN).econ(SUP_HEAL)
    assert near(at["margin"], CFG["target_margin"])                            # at the ceiling the margin is the target
    capped = econ.Market(CFG, RECIPES, {**BUY, F_TARGENA: {"server": 218, "odyle": 5000}}, MEDIAN).econ(SUP_HEAL)
    assert next(i for i in capped["inputs"] if i["item"] == F_TARGENA)["ceiling"] == 5000
    cheap = econ.Market(CFG, RECIPES, {**BUY, F_TARGENA: {"server": 218, "odyle": 100}}, MEDIAN)
    assert cheap.cost(F_TARGENA).source == "odyle"


def test_demand_and_measured_rates():
    obs = [(0, 50), (43200, 40), (86400, 60), (129600, 37), (172800, 37)]      # -10, restock, -23 over 2 days
    assert near(econ.daily_demand(obs), 16.5)
    c = CFG["craft"]
    assert econ.measured_craft(c, {"attempts": 29, "successes": 20, "combos": 0}) == c
    got = econ.measured_craft(c, {"attempts": 40, "successes": 38, "combos": 30, "combo_successes": 21})
    assert near(got["base_success"], 0.95) and near(got["combo_success"], 0.7)


def test_cross_market():
    rows = econ.cross_market({1: {"server": 1000, "world": 1500}, 2: {"server": 1000, "world": 1050}}, CFG["fees"], 0.10)
    assert [(r["item"], r["buy_on"]) for r in rows] == [(1, "server")] and near(rows[0]["gain"], 170)


def test_schema_errors_are_loud():
    for bad in ({}, {"items": []}, {"items": [{"name": "x"}]},
                {"items": [{"itemId": 1, "name": "x", "yours": {"price": 5, "observedAt": "soon"}}]}):
        try:
            source.parse_servercompare(bad)
            raise AssertionError(f"accepted {bad}")
        except source.SchemaError:
            pass
    try:
        source.parse_crafting({"recipes": [{"profession": "Alchemy", "ingredients": [{"itemId": 1, "quantity": 1}]}], "items": {}})
        raise AssertionError("accepted a recipe without an output")
    except source.SchemaError as e:
        assert "itemId" in str(e)


def fresh_db():
    db = sqlite3.connect(":memory:")
    db.row_factory = sqlite3.Row
    db.executescript(store.SCHEMA)
    return db


def run(db, now, fetch=None, sent=None):
    data = fixtures.build(now)
    fetch = fetch or (lambda name, **p: data.get(f"history_{p['item']}", {"observations": []}) if name == "history" else data[name])
    return poll.cycle(db, CFG, now, fetch, push=lambda a: (sent if sent is not None else []).append(a) or True, sleep=lambda s: None)


def test_full_cycle_on_fixtures():
    db, sent = fresh_db(), []
    db.execute("INSERT INTO inventory (item_id, qty) VALUES (7, 20)")          # Lesser Manastones in stock
    db.execute("INSERT INTO listings (item_id, qty, price, market) VALUES (22, 5, 19500, 'server')")
    snap, fired = run(db, NOW, sent=sent)
    by = {e["name"]: e for e in snap["rows"]}
    assert snap["rows"][0]["name"] == "Superior Wind Serum" and len(snap["rows"]) == 6
    for name, profit, sales in (("Superior Wind Serum", 27500, 23), ("Superior Healing Potion", 12600, 32),
                                ("Superior Life Serum", 8600, 24), ("Wind Serum", 6200, 13), ("Mana Potion", 4800, 15)):
        assert abs(by[name]["profit"] - profit) / profit < 0.06, (name, by[name]["profit"])
        assert abs(by[name]["demand"] - sales) < 0.1 * sales, (name, by[name]["demand"])   # a restock hides that hour's sales
    assert by["Intermediate Manastone"]["profit"] < -180000                    # sell the Lessers instead
    assert by["Superior Wind Serum"]["batch"] in (15, 16)                         # a third of ~23 a day, for 2 days
    hp = by["Superior Healing Potion"]                                         # 2 days of a third of sales, minus the 5 listed
    assert hp["stock"] == 5 and hp["batch"] == round(hp["demand"] * CFG["batch_share"] * 2 - 5)
    assert not by["Superior Wind Serum"]["stock_first"]
    assert not by["Superior Wind Serum"]["world_cap"]
    db.execute("INSERT INTO obs VALUES (21, 'world', ?, 40000, 3)", (NOW + 1,))    # World Market undercuts the server
    capped = {e["output"]: e for e in store.snapshot(db, CFG, NOW + 2)["rows"]}[21]
    assert capped["world_cap"] and capped["market"] == "server"
    assert abs(capped["sell_value"] - 40000 * 1.05 * CFG["fees"]["server_sell_keep"]) < 1e-6
    db.execute("DELETE FROM obs WHERE item_id = 21 AND observed_at = ?", (NOW + 1,))
    db.execute("INSERT INTO inventory (item_id, qty) VALUES (22, 200)")       # 200 potions: over 2 days of sales
    db.execute("INSERT INTO inventory (item_id, qty, status) VALUES (21, 500, 'bound')")   # bound: does not count
    again = {e["output"]: e for e in store.snapshot(db, CFG, NOW)["rows"]}
    assert again[22]["batch"] == 0 and again[22]["stock_first"] and again[21]["stock"] == 0
    assert {snap["name"](s["item"]) for s in snap["shopping"]} == {"Aria", "Targena", "Fresh Aria", "Fresh Targena", "Spiritstone Powder"}
    assert [snap["name"](r["item"]) for r in snap["cross"]] == ["Ink"]
    kinds = {a["kind"] for a in fired}
    assert "buy" in kinds and "undercut" in kinds and "health" not in kinds and len(sent) == len(fired)
    # same conditions a poll later: nothing is repeated inside the de-dup window
    again = run(db, NOW + 600)[1]
    assert [a for a in again if a["kind"] != "digest"] == []
    # after the window they fire again
    assert any(a["kind"] == "buy" for a in run(db, NOW + 7 * 3600)[1])


def test_health_and_digest():
    db = fresh_db()

    def broken(name, **p):
        raise source.SchemaError("servercompare: expected items, got ['error', 'ok']")
    fired = run(db, NOW, fetch=broken)[1]
    health = {a["key"]: a for a in fired if a["kind"] == "health"}
    assert set(health) == {"stale", "source"} and "expected items" in health["source"]["message"]
    assert not any(a["kind"] == "digest" for a in fired)                       # nothing to digest without data

    db = fresh_db()
    assert sum(a["kind"] == "digest" for a in run(db, NOW)[1]) == 1            # NOW is past 08:00 in Toronto
    assert not any(a["kind"] == "digest" for a in run(db, NOW + 600)[1])       # once a day
    stale = run(db, NOW + 3 * 3600, fetch=broken)[1]                           # source down for 3 hours
    assert {"stale", "source"} <= {a["key"] for a in stale if a["kind"] == "health"}


def test_kinah_ledger():
    db = fresh_db()
    store.book(db, "other", 500, at=1)                                         # before the start: not counted
    store.book(db, "start", 231700, at=2)
    store.book(db, "fee", -0.02 * 5 * 49999, 22, 5, at=3)                     # listed 5 at 49,999
    store.book(db, "sale", 0.90 * 5 * 49999, 22, 5, at=4)                     # sold: price minus the 10% tax
    store.book(db, "npc", -1200, at=5)
    k = store.kinah(db)
    assert k["start"]["amount"] == 231700 and abs(k["total"]["sale"] + k["total"]["fee"] - 0.88 * 5 * 49999) < 1e-6
    assert abs(k["balance"] - (231700 + 0.88 * 5 * 49999 - 1200)) < 1e-6 and abs(k["net"] - (k["balance"] - 231700)) < 1e-6


def test_buy_alert_price_age_and_depth():
    row = {"item": 5, "unit": 900, "source": "server", "ceiling": 1000, "for": 9, "under": True}
    snap = {"age": 60, "now": 10_000, "name": str, "sold": [], "listings": [], "crafted": set(), "asks": {}, "median": {},
            "for_sale": {}, "shopping": [{**row, "seen_at": 10_000 - 6 * 60}]}
    buy = [a for a in alerts.evaluate(snap, CFG, {}) if a["kind"] == "buy"]
    assert len(buy) == 1 and "seen 6 min ago" in buy[0]["message"] and buy[0]["depth"] == (5, 900)
    old = {**snap, "shopping": [{**row, "seen_at": 10_000 - 16 * 60}]}         # over 15 min: the listing may be gone
    assert not [a for a in alerts.evaluate(old, CFG, {}) if a["kind"] == "buy"]
    db, sent = fresh_db(), []
    alerts.dispatch(db, buy, CFG, 10_000, push=lambda a: sent.append(a) or True,
                    enrich=lambda a: {**a, "message": a["message"] + " +depth"})
    assert sent[0]["message"].endswith("+depth")
    assert source.parse_depth({"levels": [{"price": 950, "units": 3, "listings": 1}, {"price": 900, "units": 1}]}) == (1, None)
    assert source.parse_depth({"captured_at": None, "levels": []}) is None and source.parse_depth({"levels": [{"x": 1}]}) is None


def test_reference_price():
    # 10 listings at 100 -> 7 (3 sold at 100), price drops to 80 -> 5 (2 sold at 80), restock to 9 hides nothing
    obs = [(100, 10), (100, 7), (80, 7), (80, 5), (90, 9), (90, 9)]
    assert econ.probable_sales(obs) == (100, 5) and econ.probable_sales([(5, 1)]) == (None, 0)
    assert econ.probable_sales([(100, 3), (120, 2)]) == (100, 1)             # sold at the ask seen just before
    assert econ.reference(None, (100, 12), 140, 10) == (100, "sales")
    assert econ.reference(None, (100, 5), 140, 10) == (140, "asks")           # too few sales yet
    assert econ.reference(95, (100, 12), 140, 10) == (95, "game")             # the game's own average wins
    assert econ.reference(None, (None, 0), None, 10) == (None, None)


def test_reserve_for_planned_crafts():
    r = econ.Recipe(1, ((2, 2), (3, 1)))
    m = econ.Market({**CFG, "craft": {**CFG["craft"], "base_success": 1.0, "combo_trigger": 0}},
                    {1: r, 2: econ.Recipe(2, ((4, 3),))}, {2: {"server": 500}, 3: {"server": 10}, 4: {"server": 1}}, {1: {"server": 2000}})
    e = m.econ(1)
    assert e["inputs"][0]["source"] == "craft"                                 # input 2: 3 x item 4 beats buying it
    got = store.reserve(m, [{**e, "batch": 4}], {2: 5, 3: 100, 4: 50})         # 4 crafts need 8 of item 2, 4 of item 3
    assert got == {2: 5, 3: 4, 4: 9}                                           # 5 held of 2, the other 3 from 9 of item 4


def test_move_stock():
    db = fresh_db()
    assert store.move_stock(db, 5, 10) == 10                                   # new item
    db.execute("UPDATE inventory SET status = 'keep' WHERE item_id = 5")
    assert store.move_stock(db, 5, -4) == -4 and db.execute("SELECT qty, status FROM inventory").fetchone()[:] == (6, "keep")
    assert store.move_stock(db, 5, -9) == -6                                   # never below 0: the row goes
    assert db.execute("SELECT COUNT(*) FROM inventory").fetchone()[0] == 0


def test_relist_price():
    assert econ.relist_price(58888, 79994, {79994}, 50000) == (58887, False)    # undercut by a competitor
    assert econ.relist_price(49999, 50000, {49999, 50000}, 40000) == (49999, False)  # my own cheaper stack: match it
    assert econ.relist_price(30000, 79994, {79994}, 50000) == (29999, True)     # under the floor: hold instead
    assert econ.relist_price(80000, 79994, {79994}, 50000) is None and econ.relist_price(None, 1, set(), 0) is None


def test_stock_and_hold_alerts():
    snap = {"age": 60, "name": str, "sold": [], "shopping": [], "listings": [], "crafted": {8},
            "asks": {7: {"server": 55000}, 8: {"server": 700}, 9: {"server": 100}},
            "median": {7: {"server": 47000}, 8: {"server": 1000}, 9: {"server": 1000}},
            "for_sale": {7: 20, 8: 3, 9: 50}}
    got = {(a["kind"], a["key"]) for a in alerts.evaluate(snap, CFG, {})}
    assert got == {("stock", "7"), ("hold", "8")}       # 17% over median; 8 is crafted and under its floor, raw 9 is not watched
    rows = [{"output": 1, "name": "A", "profit": 900}, {"output": 2, "name": "B", "profit": 50}]
    hist = {1: {"avg": 500, "n": 40, "last": 520}, 2: {"avg": -30, "n": 40, "last": -10}}
    msgs = [a["title"] for a in alerts.evaluate({**snap, "sold": rows, "for_sale": {}}, CFG, hist)]
    assert msgs == ["A profit jumped", "B turned profitable"]


if __name__ == "__main__":
    tests = [f for n, f in sorted(globals().items()) if n.startswith("test_")]
    for t in tests:
        t()
    print(f"{len(tests)} tests passed")
