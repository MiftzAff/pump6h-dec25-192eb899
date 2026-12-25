"""Pump.fun paper bot v2: mature-curve tape momentum, small first buy, pyramid.

v1 bought any young coin up 35% from its first print and lost heavily: that
is exit liquidity for the launch bundle. This version waits for a curve to
mature, then reads its recent trade tape -- net SOL inflow over a rolling
window, several distinct buyers, no single wallet dominating, price rising
but not vertical, sitting near its window high, and inflow accelerating.
The first buy is small; size is added only into strength while net flow
stays positive. Exits are tight: stop-loss, take-profit, trailing give-back,
time stop. Turnover across the five slots must still clear the distinct-mint
guardrail, so filters relax in steps if trading is too slow late on.

Protocol: agent-fun/replay/v2, hello + batches on stdin, one reply per batch
on stdout. Deterministic: no clocks, no randomness, sorted iteration where
order could otherwise depend on hash seeds.
"""

import json
import sys
from collections import deque

LAMPORTS = 1_000_000_000
WINDOW = 600                    # tape window, slots (~4 minutes)
MIN_AGE = 250                   # fresh curves are mostly bundled launches
MAX_AGE = 6000
MIN_REAL = 8 * LAMPORTS
MAX_REAL = 45 * LAMPORTS
MIN_NET = 4 * LAMPORTS       # 3 SOL net inflow in window: only real demand
MIN_BUYS = 16
MIN_BUYERS = 10
MAX_BUYER_SHARE = 0.45
MIN_UP = 1.08                   # price vs window start
MAX_UP = 1.6
NEAR_HIGH = 0.92
FIRST_STAKE = 4 * LAMPORTS // 100    # 0.06 SOL
ADD_STAKE = 3 * LAMPORTS // 100      # 0.04 SOL per add
MAX_STAKE = 10 * LAMPORTS // 100     # 0.14 SOL per coin
MIN_STAKE = 3 * LAMPORTS // 100
ADD_DELAY = 60
SLIPPAGE_BPS = 2000

TAKE_PROFIT = 1.45
STOP_LOSS = 0.88
TRAIL_ARM = 1.25
TRAIL_GIVEBACK = 0.85
TIME_STOP = 1200
TIME_STOP_MAX = 1.12

RELAX_AT = ((8000, 0.7), (18000, 0.45), (32000, 0.25))


class Curve:
    __slots__ = ("mint", "created", "vq", "vt", "real_q", "complete", "tape")

    def __init__(self, mint, slot):
        self.mint = mint
        self.created = slot
        self.vq = 0
        self.vt = 0
        self.real_q = 0
        self.complete = False
        # tape rows: (slot, is_buy, sol_lamports, user, price_after)
        self.tape = deque()

    def price(self):
        return self.vq / self.vt if self.vt > 0 and self.vq > 0 else 0.0


class Bot:
    def __init__(self, hello):
        self.caps = hello["caps"]
        fees = hello["fees"]
        self.tx_fee = int(fees["base_fee_lamports"]) + int(fees["priority_fee_lamports"])
        self.cash = int(hello["capital"]["lamports"])
        self.positions = {}
        self.curves = {}
        self.pending_buys = {}      # client_id -> (mint, quote)
        self.pending_sells = set()
        self.bought_at = {}
        self.last_add = {}
        self.last_buy_price = {}
        self.spent = {}             # mint -> lamports committed by us
        self.peak_ratio = {}
        self.traded = set()
        self.dead = set()
        self.counter = 0
        self.seq = -1
        self.slot = -1

    def curve(self, mint, slot):
        c = self.curves.get(mint)
        if c is None:
            c = Curve(mint, slot)
            self.curves[mint] = c
        return c

    def apply(self, batch):
        self.seq = batch["seq"]
        self.slot = batch["slot"]
        for fill in batch["fills"]:
            self.pending_buys.pop(fill.get("client_id"), None)
        account = batch["account"]
        self.cash = int(account["cash_lamports"])
        self.positions = {}
        for p in account["positions"]:
            tokens = int(p["token_amount"])
            if tokens > 0:
                self.positions[p["mint"]] = (tokens, int(p["cost_lamports"]))
        self.pending_sells = {m for m in self.pending_sells if m in self.positions}
        for m in batch["marks"]:
            c = self.curve(m["mint"], m["slot"])
            c.vq = int(m["virtual_quote_reserves"])
            c.vt = int(m["virtual_token_reserves"])
            c.real_q = int(m["real_quote_reserves"])
        for e in batch["events"]:
            c = self.curve(e["mint"], e["slot"])
            kind = e["event"]
            if kind == "CreateEvent":
                c.created = e["slot"]
                c.vq = int(e["virtual_quote_reserves"])
                c.vt = int(e["virtual_token_reserves"])
                c.real_q = int(e.get("real_quote_reserves", 0))
            elif kind == "TradeEvent":
                c.vq = int(e["virtual_quote_reserves"])
                c.vt = int(e["virtual_token_reserves"])
                c.real_q = int(e["real_quote_reserves"])
                sol = int(e.get("quote_amount") or e.get("sol_amount") or 0)
                c.tape.append((e["slot"], bool(e.get("is_buy")), sol,
                               e.get("user", ""), c.price()))
                while c.tape and c.tape[0][0] < self.slot - WINDOW:
                    c.tape.popleft()
            else:
                c.complete = True
                self.dead.add(e["mint"])

    def free_cash(self):
        free = self.cash
        for _mint, quote in self.pending_buys.values():
            free -= quote + self.tx_fee
        return free

    def committed(self):
        mints = set(self.positions)
        for mint, _q in self.pending_buys.values():
            mints.add(mint)
        return len(mints)

    def next_id(self):
        self.counter += 1
        return "o%d" % self.counter

    def relax(self):
        factor = 1.0
        if len(self.traded) < 24:
            for mark, f in RELAX_AT:
                if self.seq >= mark:
                    factor = f
        return factor

    def tape_stats(self, c):
        """(net, buys, buyers, max_share, up, near_high, accel_ok) or None."""
        rows = [r for r in c.tape if r[0] >= self.slot - WINDOW]
        if len(rows) < 4:
            return None
        net = 0
        buy_sol = 0
        buys = 0
        per_buyer = {}
        older_net = 0
        newer_net = 0
        mid = self.slot - WINDOW // 2
        for slot, is_buy, sol, user, _price in rows:
            signed = sol if is_buy else -sol
            net += signed
            if slot < mid:
                older_net += signed
            else:
                newer_net += signed
            if is_buy:
                buys += 1
                buy_sol += sol
                per_buyer[user] = per_buyer.get(user, 0) + sol
        if buy_sol <= 0:
            return None
        max_share = max(per_buyer.values()) / buy_sol
        start_price = rows[0][4]
        high = max(r[4] for r in rows)
        price = c.price()
        if start_price <= 0 or high <= 0 or price <= 0:
            return None
        return (net, buys, len(per_buyer), max_share,
                price / start_price, price / high, newer_net >= older_net)

    def exits(self, orders):
        for mint in sorted(self.positions):
            if mint in self.pending_sells:
                continue
            if len(orders) >= self.caps["max_orders_per_batch"]:
                break
            tokens, cost = self.positions[mint]
            c = self.curves.get(mint)
            if c is None or c.complete or cost <= 0:
                continue
            ratio = tokens * c.price() / cost
            peak = max(self.peak_ratio.get(mint, 0.0), ratio)
            self.peak_ratio[mint] = peak
            held = self.slot - self.bought_at.get(mint, self.slot)
            if (ratio >= TAKE_PROFIT or ratio <= STOP_LOSS
                    or (peak >= TRAIL_ARM and ratio <= peak * TRAIL_GIVEBACK)
                    or (held >= TIME_STOP and ratio <= TIME_STOP_MAX)):
                orders.append({"side": "sell", "client_id": self.next_id(),
                               "mint": mint, "token_amount": str(tokens),
                               "max_slippage_bps": SLIPPAGE_BPS})
                self.pending_sells.add(mint)
                self.dead.add(mint)

    def buy(self, orders, mint, stake, free):
        cid = self.next_id()
        orders.append({"side": "buy", "client_id": cid, "mint": mint,
                       "quote_lamports": str(stake),
                       "max_slippage_bps": SLIPPAGE_BPS})
        self.pending_buys[cid] = (mint, stake)
        self.spent[mint] = self.spent.get(mint, 0) + stake
        self.last_add[mint] = self.slot
        c = self.curves[mint]
        self.last_buy_price[mint] = c.price()
        if mint not in self.bought_at:
            self.bought_at[mint] = self.slot
        self.traded.add(mint)
        return free - stake - self.tx_fee

    def entries(self, orders):
        factor = self.relax()
        free = self.free_cash()
        # Pyramid into held winners first.
        for mint in sorted(self.positions):
            if len(orders) >= self.caps["max_orders_per_batch"]:
                return
            if mint in self.pending_sells or mint in self.dead:
                continue
            if self.slot - self.last_add.get(mint, -10 ** 9) < ADD_DELAY:
                continue
            if self.spent.get(mint, 0) >= MAX_STAKE:
                continue
            c = self.curves.get(mint)
            if c is None or c.complete:
                continue
            stats = self.tape_stats(c)
            if stats is None or stats[0] <= 0:
                continue
            if c.price() < self.last_buy_price.get(mint, 0.0):
                continue
            cap = c.real_q * self.caps["max_order_bps_of_real_reserve"] // 10_000
            stake = min(cap, ADD_STAKE, MAX_STAKE - self.spent.get(mint, 0))
            if stake < MIN_STAKE or free < stake + self.tx_fee:
                continue
            free = self.buy(orders, mint, stake, free)
        # Fresh entries, best tape first.
        slots = self.caps["max_open_positions"] - self.committed()
        if slots <= 0:
            return
        candidates = []
        for mint, c in self.curves.items():
            if (mint in self.dead or mint in self.positions or c.complete):
                continue
            if any(m == mint for m, _q in self.pending_buys.values()):
                continue
            age = self.slot - c.created
            if age < MIN_AGE * factor or age > MAX_AGE / factor:
                continue
            if c.real_q < MIN_REAL * factor or c.real_q > MAX_REAL:
                continue
            stats = self.tape_stats(c)
            if stats is None:
                continue
            net, buys, buyers, share, up, near, accel = stats
            if net < MIN_NET * factor or buys < max(3, int(MIN_BUYS * factor)):
                continue
            if buyers < max(2, int(MIN_BUYERS * factor)) or share > MAX_BUYER_SHARE:
                continue
            if up < 1.0 + (MIN_UP - 1.0) * factor or up > MAX_UP:
                continue
            if near < NEAR_HIGH or not accel:
                continue
            cap = c.real_q * self.caps["max_order_bps_of_real_reserve"] // 10_000
            stake = min(cap, FIRST_STAKE)
            if stake < MIN_STAKE * factor:
                continue
            candidates.append((-(net / LAMPORTS) * up, mint, stake))
        candidates.sort()
        for _score, mint, stake in candidates:
            if slots <= 0 or len(orders) >= self.caps["max_orders_per_batch"]:
                break
            if free < stake + self.tx_fee:
                continue
            free = self.buy(orders, mint, stake, free)
            slots -= 1

    def on_batch(self, batch):
        self.apply(batch)
        orders = []
        self.exits(orders)
        self.entries(orders)
        return orders


def main():
    bot = None
    out = sys.stdout
    for line in sys.stdin.buffer:
        if not line.strip():
            continue
        msg = json.loads(line)
        kind = msg.get("type")
        if kind == "hello":
            bot = Bot(msg)
        elif kind == "batch":
            orders = bot.on_batch(msg)
            out.write(json.dumps({"type": "reply", "seq": msg["seq"],
                                  "orders": orders},
                                 separators=(",", ":")) + "\n")
            out.flush()
        elif kind == "done":
            return


if __name__ == "__main__":
    main()
