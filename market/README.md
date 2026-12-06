# market/ — Aion 2 market copilot

Personal tool for one Alchemy character on Zikel (Europe, Asmodian). It turns market prices into
crafting and selling decisions and pushes alerts to Gotify.

```sh
cp .env.example .env            # Gotify address and token
docker compose up -d --build    # then open http://localhost:8788
```

Without Docker: `uv run uvicorn app:app`. Tests: `python test_market.py` (standard library only).

## The data source is not wired

`fetch` in `source.py` is a placeholder: it raises until the HTTP request is written. Everything else
runs around it. Until then the app shows a "data source is failing" banner and raises a health alert.

To try the app meanwhile, on synthetic data shaped after the spec:

```sh
python fixtures.py data/fixtures
AION2_FIXTURES=data/fixtures uv run uvicorn app:app
```

The same folder accepts real saved responses: `servercompare.json`, `quotes.json`, `recipes.json`,
`history_<itemId>.json`.

The parsers in `source.py` follow the field names of the spec and have **not been checked against real
responses**. They fail loudly (`SchemaError` naming the keys they found) rather than compute on garbage,
so the first real run will say what to adjust.

## Files

- `config.toml` — every game rule and assumption: fees, craft rates, margins, professions, poll and alert settings
- `econ.py` — the maths, pure functions: expected items, recursive cost, sell value, profit, break-even, floor, buy ceiling, demand, cross-market
- `source.py` — the `fetch` placeholder and the parsers that validate each response
- `store.py` — SQLite: raw responses (7 days), price observations (30 days), profit history, player data; builds the snapshot the pages read
- `alerts.py` — the alert rules, de-duplication and the Gotify push
- `poll.py` — one cycle: fetch what is due (prices 10 min, history hourly per item, recipes daily), recompute, alert
- `app.py` — the pages and forms; runs a cycle every minute
- `fixtures.py` — synthetic responses for tests and for trying the app
- `test_market.py` — fee maths, expected items, Wind Serum inside Superior Wind Serum, floor and ceiling, alerts, a full cycle

## Pages

Recipes (profit per attempt, ranked), an item page with a 7-day chart and the recipe's inputs, Shopping
list with buy ceilings, Cross-market gaps, the Alerts log, and My data (inventory, listings, craft log).

## Known simplifications

Marked `ponytail:` in the code. The ones that change numbers:

- Odyle transmutation is offered for any input that is not crafted and not sold by an NPC; narrow it with the item group once real data shows the groups.
- The Odyle breakdown chain (Unique to 3 Legend, and so on) is not modelled.
- One recipe per output; buy ceilings are computed for direct inputs.
- 7-day medians come from the observations stored here, so they are thin until a week has been collected or history has been read.
