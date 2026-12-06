"""The web app: pages, the three player forms, and the poll loop.  Run: uvicorn app:app"""
import asyncio
import contextlib
import logging
import os
import pathlib
import time
from datetime import datetime
from typing import Annotated

from fastapi import FastAPI, Form, HTTPException, Request
from fastapi.responses import RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

import econ
import poll
import store

HERE = pathlib.Path(__file__).parent
CFG = econ.load_config()
DB = os.environ.get("AION2_DB", str(HERE / "data" / "market.db"))
log = logging.getLogger("market")
cache = {"at": 0.0, "snap": None}   # ponytail: one snapshot shared by all pages, rebuilt each cycle and after a form


def db():
    pathlib.Path(DB).parent.mkdir(parents=True, exist_ok=True)
    return contextlib.closing(store.connect(DB))


def run_cycle():
    with db() as d:
        cache.update(at=time.time(), snap=poll.cycle(d, CFG)[0])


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
templates = Jinja2Templates(directory=HERE / "templates")
templates.env.filters["k"] = lambda x: "n/a" if x is None else f"{x:,.0f}"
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
        "top": max([e["profit"] for e in snap["rows"] if e["profit"] > 0], default=1)})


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
                "ask": snap["asks"].get(item, {}), "chart": chart(snap["series"].get((item, "server"), []), med, floor)}
    return page(request, "item.html", load=load)


@app.get("/shopping")
def shopping(request: Request):
    return page(request, "shopping.html")


@app.get("/cross")
def cross(request: Request):
    return page(request, "cross.html")


@app.get("/alerts")
def alert_log(request: Request):
    return page(request, "alerts.html", load=lambda d, snap: {
        "log": d.execute("SELECT * FROM alerts ORDER BY at DESC LIMIT 200").fetchall()})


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


@app.post("/me/inventory")
def set_inventory(item: Annotated[str, Form()], qty: Count):
    return change("INSERT OR REPLACE INTO inventory VALUES (?, ?)" if qty else "DELETE FROM inventory WHERE item_id = ? AND ? = 0",
                  (qty,), item)


@app.post("/me/listing")
def add_listing(item: Annotated[str, Form()], qty: Annotated[int, Form(ge=1)], price: Annotated[float, Form(gt=0)],
                market: Annotated[str, Form(pattern="^(server|world)$")]):
    return change("INSERT INTO listings (item_id, qty, price, market) VALUES (?, ?, ?, ?)", (qty, price, market), item)


@app.post("/me/listing/{listing}/delete")
def delete_listing(listing: int):
    return change("DELETE FROM listings WHERE id = ?", (listing,))


@app.post("/me/craft")
def add_craft(attempts: Annotated[int, Form(ge=1)], successes: Count, combos: Count, combo_successes: Count):
    if successes > attempts or combos > successes or combo_successes > combos:
        return RedirectResponse("/me?error=Craft log: successes ≤ attempts, combos ≤ successes, combo successes ≤ combos", 303)
    return change("INSERT INTO craft_log (at, attempts, successes, combos, combo_successes) VALUES (?, ?, ?, ?, ?)",
                  (time.time(), attempts, successes, combos, combo_successes))
