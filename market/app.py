"""The web app: pages, the three player forms, and the poll loop.  Run: uvicorn app:app"""
import asyncio
import contextlib
import logging
import os
import pathlib
import time
import urllib.parse
from datetime import datetime
from typing import Annotated

from fastapi import FastAPI, Form, HTTPException, Request
from fastapi.responses import RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from markupsafe import Markup

import econ
import poll
import source
import store

HERE = pathlib.Path(__file__).parent
CFG = econ.load_config()
DB = os.environ.get("AION2_DB", str(HERE / "data" / "market.db"))
ICONS = pathlib.Path(DB).parent / "icons"
ICONS.mkdir(parents=True, exist_ok=True)
log = logging.getLogger("market")
cache = {"at": 0.0, "snap": None}   # ponytail: one snapshot shared by all pages, rebuilt each cycle and after a form


def db():
    pathlib.Path(DB).parent.mkdir(parents=True, exist_ok=True)
    return contextlib.closing(store.connect(DB))


def run_cycle():
    with db() as d:
        cache.update(at=time.time(), snap=poll.cycle(d, CFG, icons=ICONS, depth=source.fetch_depth)[0])


@contextlib.asynccontextmanager
async def lifespan(app):
    async def loop():
        while True:
            try:
                await asyncio.to_thread(run_cycle)
            except Exception:
                log.exception("poll cycle failed")
            await asyncio.sleep(60)         # the cycle itself decides what is due
    task = asyncio.create_task(loop())
    yield
    task.cancel()


app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None)
app.mount("/static", StaticFiles(directory=HERE / "static"), name="static")
app.mount("/icons", StaticFiles(directory=ICONS), name="icons")
templates = Jinja2Templates(directory=HERE / "templates")
templates.env.filters["k"] = lambda x: "n/a" if x is None else f"{x:,.0f}"
templates.env.globals["icon"] = lambda i: Markup(f'<img class="icon" src="/icons/{int(i)}.webp" alt="" width="28" height="28" loading="lazy">') \
    if (ICONS / f"{int(i)}.webp").exists() else ""
templates.env.filters["when"] = lambda t: datetime.fromtimestamp(t).strftime("%b %d, %H:%M")


def page(request, name, **ctx):
    with db() as d:
        if cache["snap"] is None:
            cache.update(at=time.time(), snap=store.snapshot(d, CFG))
        snap = cache["snap"]
        broken = d.execute("SELECT message FROM alerts WHERE kind = 'health' AND key = 'source' AND at > ? ORDER BY at DESC",
                           # a failure older than the last good price fetch has recovered
                           (max(time.time() - 3600, float(store.get_meta(d, "prices", 0))),)).fetchone()
        extra = ctx.pop("load", lambda d, snap: {})(d, snap)
    age = None if snap["age"] is None else (time.time() - snap["now"] + snap["age"]) / 60
    return templates.TemplateResponse(request, name, {
        "snap": snap, "cfg": CFG, "name": snap["name"], "path": request.url.path, "age": age,
        "stale": age is None or age > CFG["alerts"]["stale_minutes"], "broken": broken and broken[0], **extra, **ctx})


@app.get("/")
def recipes(request: Request):
    return page(request, "recipes.html", load=lambda d, snap: {
        "top": max([e["profit_day"] for e in snap["ranked"]], default=0) or 1})


@app.post("/settings/odyle")
def set_odyle(on: Annotated[int, Form(ge=0, le=1)]):
    with db() as d:
        store.set_meta(d, "use_odyle", on)
        d.commit()
        cache.update(at=time.time(), snap=store.snapshot(d, CFG))
    return RedirectResponse("/", 303)


@app.get("/slots")
def slots(request: Request):
    return page(request, "slots.html")


def chart(rows, median, floor, w=720, h=200):
    """Polyline points and reference lines for the 7-day price chart, or None without two observations."""
    if len(rows) < 2:
        return None
    t0, t1 = rows[0]["observed_at"], rows[-1]["observed_at"]
    vals = [r["price"] for r in rows] + [v for v in (median, floor) if v]
    pad = (max(vals) - min(vals)) * 0.08 or 1
    lo, hi = min(vals) - pad, max(vals) + pad
    y = lambda v: round(h - (v - lo) / (hi - lo) * h, 1)
    return {"w": w, "h": h, "lo": lo, "hi": hi, "median": median and y(median), "floor": floor and y(floor),
            "grid": [(y(lo + (hi - lo) * f), lo + (hi - lo) * f) for f in (0.25, 0.5, 0.75)],
            "line": " ".join(f"{(r['observed_at'] - t0) / (t1 - t0) * w:.1f},{y(r['price'])}" for r in rows)}


@app.get("/item/{item}")
def item(request: Request, item: int):
    def load(d, snap):
        if item not in snap["asks"] and item not in snap["by_output"]:
            raise HTTPException(404, "No such item")
        med = snap["median"].get(item, {}).get("server")
        floor = med and med * CFG["floor_ratio"]
        return {"item": item, "e": snap["by_output"].get(item), "median": med, "floor": floor,
                "src": snap["src"].get(item, {}).get("server"),
                "ask": snap["asks"].get(item, {}), "chart": chart(snap["series"].get((item, "server"), []), med, floor)}
    return page(request, "item.html", load=load)


@app.get("/shopping")
def shopping(request: Request):
    return page(request, "shopping.html")


@app.get("/cross")
def cross(request: Request):
    return page(request, "cross.html")


@app.get("/alerts")
def alert_log(request: Request, q: str = "", kind: str = ""):
    def load(d, snap):
        where, args = alert_filter(q, kind)
        return {"log": d.execute(f"SELECT * FROM alerts WHERE {where} ORDER BY at DESC LIMIT 200", args).fetchall(),
                "shown": d.execute(f"SELECT COUNT(*) FROM alerts WHERE {where}", args).fetchone()[0],
                "kinds": [r[0] for r in d.execute("SELECT DISTINCT kind FROM alerts WHERE hidden = 0 ORDER BY kind")],
                "q": q, "kind": kind}
    return page(request, "alerts.html", load=load)


def alert_filter(q, kind):
    """SQL for the alerts a search shows: words in the title or detail, one kind or all; deleted ones never."""
    where, args = ["hidden = 0"], []
    for word in q.split():
        where.append("(title LIKE ? OR message LIKE ?)")
        args += [f"%{word}%"] * 2
    if kind:
        where.append("kind = ?")
        args.append(kind)
    return " AND ".join(where), args


def back_to_alerts(q, kind):
    return RedirectResponse("/alerts?" + urllib.parse.urlencode({k: v for k, v in (("q", q), ("kind", kind)) if v}), 303)


# deleting hides: the row stays, so the de-dup window still keeps the same condition from firing again
@app.post("/alerts/{alert}/delete")
def delete_alert(alert: int, q: Annotated[str, Form()] = "", kind: Annotated[str, Form()] = ""):
    with db() as d:
        d.execute("UPDATE alerts SET hidden = 1 WHERE id = ?", (alert,))
        d.commit()
    return back_to_alerts(q, kind)


@app.post("/alerts/delete")
def delete_alerts(q: Annotated[str, Form()] = "", kind: Annotated[str, Form()] = ""):
    """Every alert the current search shows, not only the first page."""
    where, args = alert_filter(q, kind)
    with db() as d:
        d.execute(f"UPDATE alerts SET hidden = 1 WHERE {where}", args)
        d.commit()
    return back_to_alerts(q, kind)


@app.get("/me")
def me(request: Request, error: str = ""):
    return page(request, "me.html", error=error, load=lambda d, snap: {
        "names": [r[0] for r in d.execute("SELECT name FROM items ORDER BY name")]})


def change(sql, args=(), item=None):
    """Run one write for a form, then send the browser back to the forms."""
    with db() as d:
        if item is not None:
            row = d.execute("SELECT item_id FROM items WHERE name = ? COLLATE NOCASE", (item.strip(),)).fetchone()
            if not row:
                return RedirectResponse(f"/me?error=Unknown item: {item}", 303)
            args = (row[0], *args)
        d.execute(sql, args)
        d.commit()
        cache.update(at=time.time(), snap=store.snapshot(d, CFG))
    return RedirectResponse("/me", 303)


Count = Annotated[int, Form(ge=0)]


Status = Annotated[str, Form(pattern="^(sell|keep|bound)$")]


@app.post("/me/inventory")
def set_inventory(item: Annotated[str, Form()], qty: Count, status: Status = "sell"):
    """A quantity of 0 removes the item; a new quantity keeps the status already set unless one is given."""
    if not qty:
        return change("DELETE FROM inventory WHERE item_id = ?", (), item)
    return change("""INSERT INTO inventory (item_id, qty, status) VALUES (?, ?, ?)
                     ON CONFLICT (item_id) DO UPDATE SET qty = excluded.qty, status = excluded.status""", (qty, status), item)


@app.post("/me/inventory/{item}")
def update_inventory(item: int, qty: Count, status: Status):
    """One row of the inventory table: its quantity and status; 0 removes it."""
    if not qty:
        return change("DELETE FROM inventory WHERE item_id = ?", (item,))
    return change("UPDATE inventory SET qty = ?, status = ? WHERE item_id = ?", (qty, status, item))


@app.post("/me/listing")
def add_listing(item: Annotated[str, Form()], qty: Annotated[int, Form(ge=1)], price: Annotated[float, Form(gt=0)],
                market: Annotated[str, Form(pattern="^(server|world)$")], fee_paid: Annotated[int, Form()] = 1,
                take: Annotated[int, Form()] = 0):
    """take: the listed units leave the inventory (an unticked box sends nothing, so 0 is the default)."""
    with db() as d:
        row = d.execute("SELECT item_id FROM items WHERE name = ? COLLATE NOCASE", (item.strip(),)).fetchone()
        if not row:
            return RedirectResponse(f"/me?error=Unknown item: {item}", 303)
        d.execute("INSERT INTO listings (item_id, qty, price, market) VALUES (?, ?, ?, ?)", (row[0], qty, price, market))
        if take:
            store.move_stock(d, row[0], -qty)
        if fee_paid:
            store.book(d, "fee", -qty * price * CFG["fees"]["registration_fee"], row[0], qty, f"listed on {market}")
        return done(d)


def done(d, to="/me"):
    d.commit()
    cache.update(at=time.time(), snap=store.snapshot(d, CFG))
    return RedirectResponse(to, 303)


@app.post("/me/game-avg")
def set_game_avg(item: Annotated[str, Form()], price: Annotated[float, Form(ge=0)],
                 market: Annotated[str, Form(pattern="^(server|world)$")]):
    """The game's own 28-day average sale price; 0 removes it."""
    if price:
        return change("INSERT OR REPLACE INTO game_avg VALUES (?, ?, ?, ?)", (market, price, time.time()), item)
    return change("DELETE FROM game_avg WHERE item_id = ? AND market = ?", (market,), item)


@app.post("/me/listing/{listing}/sold")
def sold(listing: int, qty: Annotated[int, Form(ge=1)]):
    """The sale pays the price minus the tax; the registration fee was booked when listing."""
    with db() as d:
        l = d.execute("SELECT * FROM listings WHERE id = ?", (listing,)).fetchone()
        if not l:
            return RedirectResponse("/me", 303)
        qty = min(qty, l["qty"])
        f = CFG["fees"]
        keep = f[f"{l['market']}_sell_keep"] + f["registration_fee"]
        store.book(d, "sale", qty * l["price"] * keep, l["item_id"], qty, f"sold on {l['market']} at {l['price']:,.0f}")
        if qty < l["qty"]:
            d.execute("UPDATE listings SET qty = qty - ? WHERE id = ?", (qty, listing))
        else:
            d.execute("DELETE FROM listings WHERE id = ?", (listing,))
        return done(d)


@app.post("/me/listing/{listing}/delete")
def cancel_listing(listing: int):
    """Cancelled: the units come back to the inventory; the registration fee is not refunded."""
    with db() as d:
        l = d.execute("SELECT * FROM listings WHERE id = ?", (listing,)).fetchone()
        if l:
            store.move_stock(d, l["item_id"], l["qty"])
            d.execute("DELETE FROM listings WHERE id = ?", (listing,))
        return done(d)


@app.get("/kinah")
def kinah_page(request: Request, error: str = ""):
    return page(request, "kinah.html", error=error, load=lambda d, snap: {"k": store.kinah(d), "kinds": store.LEDGER_KINDS,
                "names": [r[0] for r in d.execute("SELECT name FROM items ORDER BY name")]})


@app.post("/kinah")
def add_entry(kind: Annotated[str, Form()], amount: Annotated[float, Form(ge=0)], item: Annotated[str, Form()] = "",
              qty: Annotated[int | None, Form(ge=1)] = None, note: Annotated[str, Form(max_length=200)] = ""):
    """Amounts are typed positive; what goes out (buy, npc, fee) is stored negative."""
    if kind not in store.LEDGER_KINDS:
        raise HTTPException(400, "Unknown kind")
    with db() as d:
        i = None
        if item.strip():
            row = d.execute("SELECT item_id FROM items WHERE name = ? COLLATE NOCASE", (item.strip(),)).fetchone()
            if not row:
                return RedirectResponse(f"/kinah?error=Unknown item: {item}", 303)
            i = row[0]
        store.book(d, kind, -amount if kind in ("buy", "npc", "fee") else amount, i, qty, note.strip())
        return done(d, "/kinah")


@app.post("/kinah/{entry}/delete")
def delete_entry(entry: int):
    with db() as d:
        d.execute("DELETE FROM ledger WHERE id = ?", (entry,))
        return done(d, "/kinah")


@app.post("/me/craft")
def add_craft(attempts: Annotated[int, Form(ge=1)], successes: Count, combos: Count, combo_successes: Count):
    if successes > attempts or combos > successes or combo_successes > combos:
        return RedirectResponse("/me?error=Craft log: successes ≤ attempts, combos ≤ successes, combo successes ≤ combos", 303)
    return change("INSERT INTO craft_log (at, attempts, successes, combos, combo_successes) VALUES (?, ?, ?, ?, ?)",
                  (time.time(), attempts, successes, combos, combo_successes))
