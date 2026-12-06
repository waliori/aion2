"""One poll cycle: fetch what is due, store it, recompute, alert."""
import logging
import time
from datetime import datetime
from zoneinfo import ZoneInfo

import alerts
import source
import store

log = logging.getLogger("market")


def cycle(db, cfg, now=None, fetch=source.fetch, push=alerts.push, sleep=time.sleep, icons=None, depth=None):
    """icons: a folder to download item pictures into, a few per cycle; None skips them.
    depth(item, server) -> (units, listings) | None: market depth for buy alerts about to fire; None skips it."""
    now = now or time.time()
    server, every = cfg["server_id"], cfg["poll"]
    due = lambda key, seconds: now - float(store.get_meta(db, key, 0)) >= seconds
    problems, ran = [], set()

    def step(key, seconds, work):
        """Run one fetch if it is due; a failure becomes a health alert and is retried next cycle."""
        if due(key, seconds):
            try:
                work()
                store.set_meta(db, key, now)
                ran.add(key)
                db.commit()             # never hold the write lock across the next network wait: the forms need it
            except Exception as e:      # the source is unstable: anything it throws is a health problem
                db.rollback()
                problems.append(f"{key}: {type(e).__name__}: {e}")

    def recipes():
        d = fetch("recipes")
        rec, items, npc = source.parse_crafting(d, cfg.get("faction"))
        store.put_raw(db, "recipes", d, now)
        store.put_items(db, items)
        store.put_crafting(db, rec, npc)

    def prices():
        d = fetch("servercompare", server=server)
        items, obs = source.parse_servercompare(d)
        q = fetch("quotes", server=server)
        obs += source.parse_quotes(q, now)
        store.put_raw(db, "servercompare", d, now)
        store.put_raw(db, "quotes", q, now)
        store.put_items(db, items)
        store.put_obs(db, obs, now)

    step("recipes", every["recipes"], recipes)
    step("prices", every["prices"], prices)

    # history only for what the player makes, holds or lists
    watched = set(store.craftable(db, cfg)) | {r[0] for r in db.execute("SELECT item_id FROM inventory UNION SELECT item_id FROM listings")}
    todo = [i for i in sorted(watched, key=lambda i: float(store.get_meta(db, f"history:{i}", 0)))
            if due(f"history:{i}", every["history"])][:every.get("history_per_cycle", 5)]
    for item in todo:
        if not problems:
            step(f"history:{item}", every["history"],
                 lambda: store.put_obs(db, source.parse_history(fetch("history", item=item, server=server), item), now))
            sleep(every["history_pause"])

    if icons and not problems:      # pictures only, so a failure is logged, not alerted
        for item, path in store.missing_icons(db, icons, every.get("icons_per_cycle", 20)):
            try:
                (icons / f"{item}.webp").write_bytes(source.fetch_icon(path))
            except Exception as e:
                log.warning("icon %s (%s): %s", item, path, e)
                break
            sleep(every["history_pause"] / 4)

    snap = store.snapshot(db, cfg, now)
    found = alerts.evaluate(snap, cfg, store.profit_history(db, now))
    if problems:
        found.append({"kind": "health", "key": "source", "priority": 8, "title": "Data source broken", "message": "\n".join(problems)})
    if "prices" in ran:               # one profit sample per price poll
        store.save_profits(db, snap["rows"], now)

    local = datetime.fromtimestamp(now, ZoneInfo(cfg["alerts"]["digest_tz"]))
    if (snap["rows"] and local.strftime("%H:%M") >= cfg["alerts"]["digest_time"]
            and store.get_meta(db, "digest") != str(local.date())):
        store.set_meta(db, "digest", local.date())
        found.append({**alerts.digest(snap), "key": str(local.date())})

    def enrich(al):
        if depth and al.get("depth") and cfg.get("exchange_server"):
            try:
                d = depth(al["depth"][0], cfg["exchange_server"])
            except Exception as e:      # optional data: a failure only loses the line
                log.warning("depth %s: %s", al["depth"][0], e)
                d = None
            if d:
                units, n = d
                al = {**al, "message": al["message"] + f"\n{units} units at that price" + (f" in {n} listings" if n else "")}
        return al

    fired = alerts.dispatch(db, found, cfg, now, push, enrich)
    db.commit()
    return snap, fired
