"""The data source: one fetch function, and parsers that turn its JSON into plain rows.

The API is undocumented and unstable. Parsers check every field they read and raise SchemaError
rather than compute on garbage; the poller turns that into a "data source broken" alert.
Checked against real responses on 2026-12-05 (servercompare, quotes, crafting, history).
"""
import json
import os
import pathlib
import urllib.request
from datetime import datetime

BASE = "https://a2-tracker.com"
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")
PATHS = {
    "servercompare": "/api.servercompare.ashx?server={server}",
    "recipes": "/api.crafting.ashx?locale=en-US",
    "quotes": "/api.crafting.ashx?quotes=1&server={server}",
    "history": "/api.history.ashx?item={item}&server={server}&days=7",
}


class SchemaError(Exception):
    pass


def fetch(name, **params):
    """The decoded JSON of one endpoint. name is a key of PATHS; params fill its URL."""
    if d := os.environ.get("AION2_FIXTURES"):       # read saved responses from a folder instead
        f = pathlib.Path(d, f"{name}_{params['item']}.json" if name == "history" else f"{name}.json")
        return json.loads(f.read_text()) if f.exists() or name != "history" else {"observations": []}
    url = BASE + PATHS[name].format(**params)
    # the site answers 403 to non-browser clients: send what its own front-end sends
    req = urllib.request.Request(url, headers={
        "User-Agent": os.environ.get("AION2_UA", UA),
        "Accept": "application/json, text/plain, */*",
        "Accept-Language": "en-US,en;q=0.9",
        "Referer": BASE + "/",
        "Sec-Fetch-Dest": "empty",
        "Sec-Fetch-Mode": "cors",
        "Sec-Fetch-Site": "same-origin",
    })
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return json.load(r)
    except json.JSONDecodeError as e:
        raise SchemaError(f"{name}: not JSON ({e})")


def _get(d, *keys, where):
    """d[first key present], or a SchemaError naming what was there instead."""
    if isinstance(d, dict):
        for k in keys:
            if d.get(k) is not None:
                return d[k]
    have = sorted(d) if isinstance(d, dict) else type(d).__name__
    raise SchemaError(f"{where}: expected {' or '.join(keys)}, got {have}")


def _ts(v, where):
    """observedAt as epoch seconds; accepts ISO text, seconds or milliseconds."""
    try:
        if isinstance(v, (int, float)):
            return v / 1000 if v > 1e11 else float(v)
        return datetime.fromisoformat(v.replace("Z", "+00:00")).timestamp()
    except (AttributeError, ValueError):
        raise SchemaError(f"{where}: bad observedAt {v!r}")


def _obs(item, market, q, where):
    """One (item, market, observed_at, price, listings) row, or None when nothing is listed."""
    if not isinstance(q, dict) or not q.get("price"):
        return None
    return (int(item), market, _ts(_get(q, "observedAt", where=where), where), float(q["price"]), int(q.get("listings") or 0))


def parse_servercompare(d):
    """-> (items [(id, name, grade, group)], observations)"""
    rows = d if isinstance(d, list) else _get(d, "items", where="servercompare")
    if not rows:
        raise SchemaError("servercompare: no items")
    items, obs = [], []
    for r in rows:
        i = int(_get(r, "itemId", where="servercompare item"))
        # the real "group" is a price summary dict across the server group, not a category
        cat = "/".join(str(r[k]) for k in ("category", "subCategory") if isinstance(r.get(k), str)) or None
        items.append((i, _get(r, "name", where="servercompare item"), r.get("grade"), cat))
        obs += [o for o in (_obs(i, "server", r.get("yours"), "servercompare yours"),
                            _obs(i, "world", r.get("world"), "servercompare world")) if o]
    return items, obs


def parse_quotes(d, now):
    """-> observations. A quote without observedAt is stamped with the fetch time."""
    obs = []
    for key, market in (("quotes", "server"), ("worldQuotes", "world")):
        for q in _get(d, key, where="quotes"):
            o = _obs(_get(q, "itemId", where=key), market, {"observedAt": now, **q}, key)
            if o:
                obs.append(o)
    return obs


def parse_history(d, item):
    return [o for o in (_obs(item, "server", q, "history") for q in _get(d, "observations", where="history")) if o]


def parse_crafting(d, faction=None):
    """-> (recipes [dict], items [(id, name, grade, None)], npc {item: unit Kina price})"""
    recipes = []
    for r in _get(d, "recipes", where="crafting"):
        # combo results come listed as recipes with no ingredients; every recipe is listed once per faction
        if not r.get("ingredients") or (faction and r.get("faction") not in (None, faction)):
            continue
        combo = r.get("combo") or {}
        recipes.append({
            "output": int(_get(r, "itemId", "outputItemId", "resultItemId", where="recipe")),
            "profession": _get(r, "profession", where="recipe"),
            "mastery": int(r.get("requiredMastery") or 0),
            "output_qty": int(r.get("outputQuantity") or 1),
            "combo": (combo.get("probabilityRaw") or 0) / 10000,
            "ingredients": [(int(_get(g, "itemId", where="ingredient")), int(_get(g, "quantity", where="ingredient")))
                            for g in _get(r, "ingredients", where="recipe")],
        })
    if not recipes:
        raise SchemaError("crafting: no recipes")
    items = [(int(i), v if isinstance(v, str) else _get(v, "name", where="crafting items"),
              None if isinstance(v, str) else v.get("grade"), None)
             for i, v in _get(d, "items", where="crafting").items()]
    npc = {}
    for i, offers in (d.get("npcPrices") or {}).items():
        kina = [o["price"] / (o.get("bundle") or 1) for o in offers
                if o.get("price") and any(k in str(o.get("currency") or "kina").lower() for k in ("kina", "gold"))]
        if kina:
            npc[int(i)] = min(kina)
    return recipes, items, npc
