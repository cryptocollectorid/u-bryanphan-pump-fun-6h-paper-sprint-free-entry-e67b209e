"""Hot-launch sniper for the pump.fun 6h paper sprint (agent-fun/replay/v2).

Protocol: the harness sends one ``hello`` message, then a stream of ``batch``
messages (each with a ``seq`` and a ``slot`` plus Trade/Create/Complete events,
marks, fills and the account), then ``done``. This bot answers every ``batch``
with exactly one ``reply`` line carrying its ``orders`` for that ``seq``.

Strategy, in my own design (inspired by, not copied from, the kit pilots):
buy only launches that are already hot in their first seconds -- real SOL
reserve at least 1 SOL (so the 1%-of-real-reserve buy cap still allows a
0.01+ SOL buy, the guardrail round-trip size), at least 3 distinct
non-creator buyers, positive net inflow, creator not sold, creator's own
buy at most 2 SOL, and price no more than 2x its create price. One small
equal stake (0.05 SOL) per coin, at most 5 open positions, at most one entry
per coin. Exits: take profit +25%, stop loss -10%, a trailing stop once up
15% (exit on a 10% fall from peak), a stale exit after 1200 slots held
without reaching +5%, and an immediate exit if the creator sells while held.
A curve that completes is closed by the replay itself.

Determinism: integer lamport arithmetic only, no randomness, no clock, no
network, no I/O. All iteration over held positions / candidate coins is in
sorted-mint order or in batch-event order, never in set/hash order.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))

import makefun_bot  # noqa: E402  (after the sys.path line: -P leaves the script dir off sys.path)

LAMPORTS_PER_SOL = makefun_bot.LAMPORTS_PER_SOL
FEE_BPS = 125  # protocol 95 + creator 30 bps charged on curve trades
BPS = 10_000

# --- entry ---
ENTRY_AGE_MAX_SLOTS = 180
MIN_REAL_SOL = 3_000_000_000          # 3 SOL: buy cap (1% of real) >= 0.03 SOL
STAKE_LAMPORTS = 50_000_000           # 0.05 SOL per coin
MIN_BUYERS = 8                        # distinct non-creator buyers before entry
MAX_DEV_BUY = 500_000_000            # creator's own buy at most 0.5 SOL
MIN_NET_INFLOW = 300_000_000          # net SOL bought (buys minus sells) >= 0.3
MIN_RUNUP_NUM = 120                   # price now at least 1.2x create price
MIN_RUNUP_DEN = 100
MAX_RUNUP_NUM = 2                     # price now at most 2x create price
MAX_RUNUP_DEN = 1
COOLDOWN_SLOTS = 300

# --- exits ---
TAKE_PROFIT_NUM = 120                 # value >= cost * 120/100
TAKE_PROFIT_DEN = 100
STOP_LOSS_NUM = 95                    # value <= cost * 95/100
STOP_LOSS_DEN = 100
TRAIL_ARM_NUM = 110                   # trailing stop arms once value >= cost * 110/100
TRAIL_ARM_DEN = 100
TRAIL_NUM = 92                        # exit when value <= peak * 92/100
TRAIL_DEN = 100
MAX_HOLD_SLOTS = 600
STALE_SLOTS = 600                     # no trade for this long while held -> exit
STALE_MIN_NUM = 105                   # ... unless already up 5%
STALE_MIN_DEN = 100
MAX_SLIPPAGE_BPS = 10_000


def ceil_div(a, b):
    return -(-a // b)


def sell_value(tokens, vq, vt):
    """Lamports a sell of `tokens` against (vq, vt) would pay, curve fees off."""
    if tokens <= 0 or vt <= 0 or vq <= 0:
        return 0
    q = (tokens * vq) // (vt + tokens)
    return q - ceil_div(q * FEE_BPS, BPS)


class Coin:
    __slots__ = (
        "created_slot", "creator", "vq0", "vt0", "dev_buy", "dev_sold",
        "buyers", "bought", "sold", "last_trade_slot", "decided",
        "last_exit_slot", "entries",
    )

    def __init__(self, created_slot, creator, vq0, vt0):
        self.created_slot = created_slot
        self.creator = creator
        self.vq0 = vq0
        self.vt0 = vt0
        self.dev_buy = 0
        self.dev_sold = False
        self.buyers = set()
        self.bought = 0
        self.sold = 0
        self.last_trade_slot = created_slot
        self.decided = False
        self.last_exit_slot = -10**12
        self.entries = 0


class Held:
    __slots__ = ("opened_slot", "peak", "exiting")

    def __init__(self, opened_slot):
        self.opened_slot = opened_slot
        self.peak = 0
        self.exiting = False


coins = {}
held = {}


def on_batch(state, batch):
    now = batch["slot"]
    tx = state.tx_fee_lamports()
    orders = []
    cap_orders = state.hello["caps"]["max_orders_per_batch"]

    # --- fold this batch's events into the per-coin tapes ---
    traded = []
    for e in batch["events"]:
        mint = e["mint"]
        kind = e["event"]
        if kind == "CreateEvent":
            if mint not in coins:
                coins[mint] = Coin(
                    e["slot"], e["creator"],
                    int(e["virtual_quote_reserves"]),
                    int(e["virtual_token_reserves"]),
                )
            traded.append(mint)
        elif kind == "TradeEvent":
            c = coins.get(mint)
            if c is None:
                c = Coin(e["slot"], e["creator"], 0, 0)
                coins[mint] = c
            sol = int(e["sol_amount"])
            c.last_trade_slot = e["slot"]
            if e["is_buy"]:
                c.bought += sol
                if e["user"] == c.creator:
                    c.dev_buy += sol
                else:
                    c.buyers.add(e["user"])
            else:
                c.sold += sol
                if e["user"] == c.creator:
                    c.dev_sold = True
            traded.append(mint)
        else:  # CompleteEvent
            c = coins.get(mint)
            if c is not None:
                c.decided = True

    # --- exits first, in sorted-mint order for determinism ---
    pending_sell = set()
    pending_buy = set()
    for po in state.pending.values():
        if po.order["side"] == "sell":
            pending_sell.add(po.order["mint"])
        else:
            pending_buy.add(po.order["mint"])

    for mint in sorted(held):
        h = held[mint]
        pos = state.positions.get(mint)
        curve = state.curves.get(mint)
        if pos is None:
            if mint not in pending_buy and mint not in pending_sell:
                del held[mint]
                c = coins.get(mint)
                if c is not None:
                    c.last_exit_slot = now
            continue
        if curve is None or curve.complete:
            continue
        if mint in pending_sell:
            continue
        cost = int(pos.cost_lamports)
        tokens = int(pos.token_amount)
        value = sell_value(tokens, curve.virtual_quote_reserves,
                           curve.virtual_token_reserves) - tx
        if value > h.peak:
            h.peak = value
        c = coins.get(mint)
        dev_sold = bool(c and c.dev_sold)
        exit_now = False
        if value * TAKE_PROFIT_DEN >= cost * TAKE_PROFIT_NUM:
            exit_now = True
        elif value * STOP_LOSS_DEN <= cost * STOP_LOSS_NUM:
            exit_now = True
        elif (h.peak * TRAIL_ARM_DEN >= cost * TRAIL_ARM_NUM
              and value * TRAIL_DEN <= h.peak * TRAIL_NUM):
            exit_now = True
        elif dev_sold:
            exit_now = True
        elif (now - h.opened_slot > MAX_HOLD_SLOTS
              and value * STALE_MIN_DEN < cost * STALE_MIN_NUM):
            exit_now = True
        elif (c is not None and now - c.last_trade_slot > STALE_SLOTS
              and value * STALE_MIN_DEN < cost * STALE_MIN_NUM):
            exit_now = True
        if not exit_now:
            continue
        if len(orders) >= cap_orders:
            break
        orders.append({"side": "sell", "mint": mint,
                       "token_amount": tokens,
                       "max_slippage_bps": MAX_SLIPPAGE_BPS})
        h.exiting = True

    # --- entries, in batch-event order ---
    free = state.free_cash_lamports()
    slots_left = (state.hello["caps"]["max_open_positions"]
                  - state.committed_position_count())
    seen = set()
    for mint in traded:
        if mint in seen:
            continue
        seen.add(mint)
        if len(orders) >= cap_orders or slots_left <= 0:
            break
        if mint in held or mint in pending_buy or mint in pending_sell:
            continue
        c = coins.get(mint)
        if c is None or c.decided or c.entries >= 1:
            continue
        if c.created_slot is None or now - c.created_slot > ENTRY_AGE_MAX_SLOTS:
            continue
        if now - c.last_exit_slot < COOLDOWN_SLOTS:
            continue
        if c.dev_sold or c.dev_buy > MAX_DEV_BUY:
            continue
        if len(c.buyers) < MIN_BUYERS:
            continue
        if c.bought - c.sold < MIN_NET_INFLOW:
            continue
        if c.sold * 4 > c.bought:
            continue
        curve = state.curves.get(mint)
        if curve is None or curve.complete:
            continue
        if curve.real_quote_reserves < MIN_REAL_SOL:
            continue
        if c.vq0 > 0 and c.vt0 > 0:
            # price now between 1.05x and 2x create price, cross-multiplied:
            # vq/vt >= 1.05 * vq0/vt0  and  vq/vt <= 2 * vq0/vt0
            if (curve.virtual_quote_reserves * c.vt0 * MIN_RUNUP_DEN
                    < MIN_RUNUP_NUM * c.vq0 * curve.virtual_token_reserves):
                continue
            if (curve.virtual_quote_reserves * c.vt0
                    > MAX_RUNUP_NUM * c.vq0 * curve.virtual_token_reserves
                    // MAX_RUNUP_DEN):
                continue
        buy_cap = state.max_buy_lamports(mint) * 97 // 100
        amount = min(buy_cap, STAKE_LAMPORTS)
        if amount < 10_000_000 or free < amount + tx:
            continue
        orders.append({"side": "buy", "mint": mint,
                       "quote_lamports": amount,
                       "max_slippage_bps": MAX_SLIPPAGE_BPS})
        free -= amount + tx
        slots_left -= 1
        c.decided = True
        c.entries += 1
        held[mint] = Held(now)

    return orders


if __name__ == "__main__":
    makefun_bot.run(on_batch)
