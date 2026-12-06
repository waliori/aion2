"""Recipe economics. Pure functions over normalized data, no I/O.

  buy[item]    = {"server": ask, "world": ask, "npc": unit price, "odyle": same-grade Odyle ask}
  median[item] = {"server": 7-day median ask, "world": 7-day median ask}
  recipes[output item] = Recipe
A missing key means that source does not exist for the item.
"""
import pathlib
import tomllib
from dataclasses import dataclass


@dataclass(frozen=True)
class Recipe:
    output: int
    ingredients: tuple          # ((item, quantity), ...)
    output_qty: int = 1
    combo: float | None = None  # combo trigger chance; None = the config's default
    profession: str = ""
    mastery: int = 0


@dataclass(frozen=True)
class Cost:
    total: float   # per unit
    npc: float     # the part of it paid to an NPC (bound Kina)
    source: str    # server | world | npc | odyle | craft


def load_config(path=pathlib.Path(__file__).with_name("config.toml")):
    return tomllib.loads(pathlib.Path(path).read_text())


def expected_items(craft, trigger=None):
    """Items per attempt, before the recipe's output quantity."""
    t = craft["combo_trigger"] if trigger is None else trigger
    s = craft["combo_success"]
    on_fail = 0 if craft["combo_fail_loses_item"] else 1
    return craft["base_success"] * ((1 - t) + t * (s * 2 + (1 - s) * on_fail))


def measured_craft(craft, log, min_n=30):
    """The craft assumptions, with measured rates where the log has enough samples.
    log = {"attempts", "successes", "combos", "combo_successes"}."""
    out = dict(craft)
    if log.get("attempts", 0) >= min_n:
        out["base_success"] = log["successes"] / log["attempts"]
    if log.get("combos", 0) >= min_n:
        out["combo_success"] = log["combo_successes"] / log["combos"]
    return out


def daily_demand(obs):
    """Sales per day, by proxy: listings that disappeared between consecutive observations
    (cancellations included). obs = [(timestamp in seconds, listings), ...] oldest first."""
    if len(obs) < 2:
        return 0.0
    days = (obs[-1][0] - obs[0][0]) / 86400
    drops = sum(max(a[1] - b[1], 0) for a, b in zip(obs, obs[1:]))
    return drops / days if days > 0 else 0.0


def probable_sales(obs):
    """Probable sales from [(price, listings), ...] oldest first: each listing that disappears is taken as sold at the
    lowest ask seen just before. -> (median sale price or None, number of sales). Cancellations count too."""
    sold = []
    for (price, n), (_, m) in zip(obs, obs[1:]):
        if m < n and price:
            sold += [price] * (n - m)
    if not sold:
        return None, 0
    sold.sort()
    mid = len(sold) // 2
    return (sold[mid] if len(sold) % 2 else (sold[mid - 1] + sold[mid]) / 2), len(sold)


def reference(game, sales, asks_median, min_sales):
    """(reference sale price, where it comes from): the game's 28-day average when typed in, else the median of
    probable sales when there are enough, else the median of listed prices."""
    if game:
        return game, "game"
    if sales[0] is not None and sales[1] >= min_sales:
        return sales[0], "sales"
    return (asks_median, "asks") if asks_median else (None, None)


def relist_price(ask, price, mine, floor):
    """(price to relist at, under the floor?) for one of my listings, or None when nobody is under me.
    mine: my prices for that item on that market; when the lowest ask is one of them, match it, don't undercut myself."""
    if not ask or ask >= price:
        return None
    new = ask if ask in mine else ask - 1
    return new, bool(floor) and new < floor


def cross_market(asks, fees, threshold):
    """Items where buying on one market and relisting on the other clears the threshold.
    Untested in game: every row needs verification."""
    out = []
    for item, p in asks.items():
        s, w = p.get("server"), p.get("world")
        if not s or not w:
            continue
        for buy, at, sell, to, keep in ((w, "world", s, "server", fees["server_sell_keep"]),
                                        (s, "server", w, "world", fees["world_sell_keep"])):
            gain = sell * keep - buy * (1 + fees["buy_fee"])
            if gain / buy > threshold:
                out.append({"item": item, "buy_on": at, "buy": buy, "sell_on": to, "sell": sell,
                            "gain": gain, "pct": gain / buy})
    return sorted(out, key=lambda r: -r["pct"])


class Market:
    def __init__(self, cfg, recipes, buy, median):
        self.cfg, self.recipes, self.buy, self.median = cfg, recipes, buy, median

    def expected(self, recipe):
        return expected_items(self.cfg["craft"], recipe.combo) * recipe.output_qty

    def cost(self, item, path=()):
        """Cheapest way to get one unit: min over every buy source and crafting it. None if unknown.
        ponytail: no memo, the tree is re-walked per call; add a cache if recipes get deep."""
        fee = 1 + self.cfg["fees"]["buy_fee"]
        bound = self.cfg["npc_items_paid_with_bound_kina"]
        opts = [Cost(p, p if bound else 0.0, s) if s == "npc" else Cost(p * fee, 0.0, s)
                for s, p in self.buy.get(item, {}).items() if p]
        r = self.recipes.get(item)
        if r and item not in path:                      # path stops cycles
            ins = [(q, self.cost(i, path + (item,))) for i, q in r.ingredients]
            if all(c for _, c in ins):
                n = self.expected(r)
                opts.append(Cost(sum(q * c.total for q, c in ins) / n, sum(q * c.npc for q, c in ins) / n, "craft"))
        return min(opts, key=lambda c: c.total, default=None)

    def sell(self, item):
        """(Kina kept per item, market) at the 7-day median, on the better market. None if unsellable."""
        p, f = self.median.get(item, {}), self.cfg["fees"]
        opts = [(p[m] * f[k], m) for m, k in (("server", "server_sell_keep"), ("world", "world_sell_keep")) if p.get(m)]
        return max(opts, default=None)

    def sell_now(self, item):
        """Like sell, at the current lowest asks."""
        p, f = self.buy.get(item, {}), self.cfg["fees"]
        return max([(p[m] * f[k], m) for m, k in (("server", "server_sell_keep"), ("world", "world_sell_keep")) if p.get(m)],
                   default=None)

    def econ(self, output):
        """One attempt of the recipe, or None when a price is missing."""
        r = self.recipes[output]
        ins = [(i, q, self.cost(i, (output,))) for i, q in r.ingredients]
        sold = self.sell(output)
        if sold is None or not all(c for _, _, c in ins):
            return None
        value, market = sold
        n = self.expected(r)
        cost = sum(q * c.total for _, q, c in ins)
        npc = sum(q * c.npc for _, q, c in ins)
        revenue = n * value
        now = self.sell_now(output)
        med = self.median[output]
        inputs = []
        for i, q, c in ins:
            others = cost - q * c.total
            # the input price where profit / revenue falls to the target margin
            ceiling = (revenue * (1 - self.cfg["target_margin"]) - others) / q
            odyle = self.buy.get(i, {}).get("odyle")
            if odyle:
                ceiling = min(ceiling, odyle)           # above that, transmute instead
            row = {"item": i, "qty": q, "unit": c.total, "source": c.source, "ceiling": ceiling}
            raw = self.sell(i)
            if i in self.recipes and raw:               # an input the player could sell instead
                row["uplift"] = revenue - others - q * raw[0]
            inputs.append(row)
        return {
            "output": output, "expected": n, "market": market, "sell_value": value,
            "median": med.get(market), "cost": cost, "npc_cost": npc, "revenue": revenue,
            "profit": revenue - cost, "profit_tradable": revenue - (cost - npc),
            "profit_now": now and n * now[0] - cost,
            "margin": (revenue - cost) / revenue,
            "breakeven": cost / n / self.cfg["fees"]["server_sell_keep"],
            "floor": med.get(market) * self.cfg["floor_ratio"],
            "inputs": inputs,
        }

    def shopping(self, rows):
        """Inputs to buy for the best profitable recipes, crafted inputs unfolded.
        An input wanted by several recipes keeps its highest ceiling."""
        out = {}

        def walk(e, product):
            for i in e["inputs"]:
                if i["source"] == "craft":
                    sub = self.econ(i["item"])
                    if sub:
                        walk(sub, product)
                elif i["source"] != "npc" and i["ceiling"] > out.get(i["item"], {}).get("ceiling", float("-inf")):
                    out[i["item"]] = {**i, "for": product, "under": i["unit"] < i["ceiling"]}

        for e in [r for r in rows if r["profit"] > 0][: self.cfg["shopping_top"]]:
            walk(e, e["output"])
        return sorted(out.values(), key=lambda r: r["unit"] - r["ceiling"])
