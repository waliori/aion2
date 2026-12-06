"""SYNTHETIC responses shaped after the spec, for the tests and for trying the app without the source.
Prices are chosen to land on the spec's reference numbers of 2026-12-05. Not real market data:
replace with captured responses once you have them.

    python fixtures.py DIR      # write them as JSON; then run the app with AION2_FIXTURES=DIR
"""
import json
import math
import pathlib
import sys
import time
from datetime import datetime, timezone

# id: (name, grade, server ask, world ask, NPC price, sales per day)
ITEMS = {
    1: ("Aria", "Common", 3300, 3900, None, 0),
    2: ("Targena", "Common", 550, 600, None, 0),
    3: ("Fresh Aria", "Rare", 3574, 4100, None, 0),
    4: ("Fresh Targena", "Rare", 218, 260, None, 0),
    5: ("Spiritstone Powder", "Common", 172, 190, None, 0),
    6: ("Ink", "Common", 1000, 1500, None, 0),   # world ask high enough to flag the cross-market check
    7: ("Lesser Manastone", "Rare", 47000, 49000, None, 60),
    8: ("Glass Bottle", "Common", None, None, 400, 0),
    9: ("Professional Glass Bottle", "Rare", None, None, 1200, 0),
    10: ("Healing Potion", "Common", None, None, 630, 0),
    11: ("Life Serum", "Common", None, None, 1000, 0),
    12: ("Common Odyle", "Common", 9000, 9500, None, 0),
    20: ("Wind Serum", "Rare", 13200, 15000, None, 13),
    21: ("Superior Wind Serum", "Legend", 52950, 58000, None, 23),
    22: ("Superior Healing Potion", "Legend", 18495, 20500, None, 32),
    23: ("Superior Life Serum", "Legend", 18095, 20000, None, 24),
    24: ("Mana Potion", "Rare", 8487, 9300, None, 15),
    25: ("Intermediate Manastone", "Legend", 59968, 64000, None, 42),
}
RECIPES = {  # output: ingredients
    20: [(1, 1), (2, 1), (8, 1)],
    21: [(20, 2), (3, 1), (4, 1), (9, 1)],
    22: [(10, 1), (4, 1), (9, 1)],
    23: [(11, 1), (3, 1), (9, 1)],
    24: [(2, 1), (5, 1), (9, 1)],
    25: [(7, 5), (5, 3), (6, 2)],
}
iso = lambda t: datetime.fromtimestamp(t, timezone.utc).isoformat().replace("+00:00", "Z")


def build(now=None):
    """{file name: payload} for every endpoint, with observations ending at `now`."""
    now = now or time.time()
    out = {
        "servercompare": {"items": [
            {"itemId": i, "name": n, "grade": g, "region": "Europe", "group": "Material",
             "yours": {"price": s, "listings": 200 - sales, "observedAt": iso(now - 300)},
             "world": {"price": w, "listings": 400, "observedAt": iso(now - 300)}}
            for i, (n, g, s, w, npc, sales) in ITEMS.items() if s]},
        "quotes": {"quotes": [{"itemId": i, "price": v[2], "listings": 200 - v[5]} for i, v in ITEMS.items() if v[2]],
                   "worldQuotes": [{"itemId": i, "price": v[3], "listings": 400} for i, v in ITEMS.items() if v[3]]},
        "recipes": {
            "recipes": [{"itemId": o, "profession": "Alchemy", "requiredMastery": 60, "outputQuantity": 1,
                         "ingredients": [{"itemId": i, "quantity": q} for i, q in ing],
                         "combo": {"itemId": o, "probabilityRaw": 2500}} for o, ing in RECIPES.items()],
            "items": {str(i): {"name": v[0], "grade": v[1]} for i, v in ITEMS.items()},
            "npcPrices": {str(i): [{"price": v[4], "bundle": 1, "currency": "Kina"}] for i, v in ITEMS.items() if v[4]},
        },
    }
    for i, (_, _, s, _, _, sales) in ITEMS.items():
        if not sales:
            continue
        obs, stock = [], 200
        for h in range(168, 0, -1):                      # hourly, 7 days, oldest first
            if h % 24 == 0:
                stock = 200                              # restock once a day
            stock -= (h * sales) // 24 - ((h - 1) * sales) // 24
            obs.append({"observedAt": iso(now - h * 3600), "listings": stock,
                        "price": round(s * (1 + 0.04 * math.sin(h / 9)))})
        out[f"history_{i}"] = {"observations": obs, "period": {"days": 7}}
    return out


if __name__ == "__main__":
    d = pathlib.Path(sys.argv[1])
    d.mkdir(parents=True, exist_ok=True)
    for name, payload in build().items():
        d.joinpath(f"{name}.json").write_text(json.dumps(payload))
    print(f"wrote synthetic fixtures to {d}")
