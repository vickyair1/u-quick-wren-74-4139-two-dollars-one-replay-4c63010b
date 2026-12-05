"""Two Dollars, One Replay — paper bot for a 30-minute pump.fun replay.

Three engines share one 10 SOL paper account (at most 5 open positions,
each buy capped at 1% of the coin's real SOL reserve, 2-slot latency):

A. Fresh early-flow (the validated V10 family). A coin in its first
   slots whose creator bought a sane amount, that already holds a few
   SOL of real reserve and has drawn several distinct buyers, tends to
   keep running for a short burst. Buy in slices while the entry
   window lasts, sell everything at +22%, stop at -15%, leave on a
   creator sell or after 400 slots.

B. Second-wave / completion (the structure at the top of the dev
   board). Coins that already proved demand (peak real reserve above
   ~22 SOL, many trades and buyers) are bought either on a correction
   (reserve 22-55% below its peak with buy pressure returning) or on
   the approach to completion (reserve above ~48 SOL and still
   rising, topped up while healthy). Exits trail the liquidation
   value once it is 18% ahead, stop at -16%, and leave when recent
   flow turns into clear sell pressure.

C. Guardrail breadth. The replay ranks entries that miss the minimum
   bar (round trips of at least 0.01 SOL on at least 20 coins, max
   drawdown at most 50%) below every entry that meets it, and a
   30-minute final window may only show a few dozen coins. Small
   flow-gated probes bank qualifying round trips on coins the money
   engines skip, without crowding them out of position slots.

Global brakes: a drawdown governor shrinks or stops new stakes as
equity falls from its peak, buys never commit the last slice of cash,
and every position has a hard time stop. On a flat or empty tape the
bot simply does nothing and keeps its 10 SOL.

Deterministic: iteration follows insertion order, candidates are
sorted by (score, mint), and nothing reads a clock or a random source.
Standard library only, no network.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))

import replaywire  # noqa: E402

SOL = replaywire.SOL

# -- tunables (lamports unless noted) -----------------------------------
A_MAX_AGE = 8                # slots after create for fresh entries
A_ADD_UNTIL_AGE = 12         # pyramid adds allowed until this age
A_CREATOR_MIN = 200_000_000  # 0.20 SOL
A_CREATOR_MAX = 1_900_000_000
A_RQ_MIN = 2_500_000_000
A_RQ_MAX = 55_000_000_000
A_MIN_TRADES = 4
A_MIN_BUYERS = 5
A_TARGET = 1_500_000_000     # 1.5 SOL stake goal
A_TP_BPS = 2_200             # +22% liquidation vs spent
A_SL_BPS = 1_500             # -15%
A_MAX_HOLD = 400             # slots

B_PEAK_MIN = 22_000_000_000  # proven demand: peak real reserve
B_MIN_TRADES = 25
B_MIN_BUYERS = 12
B_DIP_RQ_MIN = 9_000_000_000
B_DIP_DEPTH_MIN = 2_200      # bps below peak
B_DIP_DEPTH_MAX = 5_500
B_COMP_RQ_MIN = 48_000_000_000
B_DIP_TARGET = 900_000_000
B_COMP_TARGET = 1_600_000_000
B_TRAIL_ARM_BPS = 1_800      # trail once +18% ahead
B_TRAIL_BPS = 1_200          # sell 12% below peak liquidation
B_TP_BPS = 4_500             # hard take-profit +45%
B_SL_BPS = 1_600             # -16%
B_MAX_HOLD = 1_500
B_SELL_PRESSURE = -1_200_000_000  # window net flow that forces exit

C_STAKE = 20_000_000         # 0.02 SOL probes
C_RQ_MIN = 1_500_000_000
C_MIN_TRADES = 3
C_MIN_BUYERS = 3
C_TP_BPS = 1_000
C_SL_BPS = 900
C_MAX_HOLD = 150
C_GOAL = 22                  # qualifying round trips to bank

FLOW_WINDOW = 40             # trades kept per coin for flow math
BUY_SLIPPAGE_BPS = 2_500
SELL_SLIPPAGE_BPS = 5_000
CASH_BUFFER = 50_000_000     # keep 0.05 SOL uncommitted
MIN_BUY = 10_000_000         # 0.01 SOL, the guardrail floor


class Track:
    __slots__ = (
        "creator", "creator_buy", "creator_sold", "buyers", "sellers",
        "flow", "peak_rq", "rq_hist", "first_slot", "a_done", "b_entries",
        "c_done", "last_b_slot", "max_held_cost",
    )

    def __init__(self, slot):
        self.creator = None
        self.creator_buy = 0
        self.creator_sold = False
        self.buyers = set()
        self.sellers = set()
        self.flow = []            # (slot, signed_sol, user) recent trades
        self.peak_rq = 0
        self.rq_hist = []         # (slot, rq) recent reserve marks
        self.first_slot = slot
        self.a_done = False
        self.b_entries = 0
        self.c_done = False
        self.last_b_slot = -10_000
        self.max_held_cost = 0


class Book:
    __slots__ = ("tier", "entry_slot", "peak_value", "entry_rq", "adds")

    def __init__(self, tier, slot, rq):
        self.tier = tier
        self.entry_slot = slot
        self.peak_value = 0
        self.entry_rq = rq
        self.adds = 0


tracks = {}
books = {}
qualified = set()
peak_equity = [0]


def track_for(mint, slot):
    track = tracks.get(mint)
    if track is None:
        track = Track(slot)
        tracks[mint] = track
    return track


def observe(state, batch):
    slot = state.slot
    for event in batch.get("events") or []:
        if not isinstance(event, dict):
            continue
        mint = event.get("mint")
        if not isinstance(mint, str):
            continue
        track = track_for(mint, slot)
        kind = event.get("event")
        if kind == "CreateEvent":
            track.creator = event.get("creator") or event.get("user")
        elif kind == "TradeEvent":
            user = event.get("user")
            creator = event.get("creator") or track.creator
            if track.creator is None and creator:
                track.creator = creator
            try:
                amount = int(event.get("sol_amount") or event.get("quote_amount") or 0)
            except (TypeError, ValueError):
                amount = 0
            is_buy = bool(event.get("is_buy"))
            signed = amount if is_buy else -amount
            if user:
                if is_buy:
                    track.buyers.add(user)
                else:
                    track.sellers.add(user)
            if creator and user == creator:
                if is_buy:
                    track.creator_buy += amount
                else:
                    track.creator_sold = True
            track.flow.append((slot, signed, user))
            if len(track.flow) > FLOW_WINDOW:
                del track.flow[: len(track.flow) - FLOW_WINDOW]
    for mint, curve in state.curves.items():
        track = track_for(mint, slot)
        if curve.rq > track.peak_rq:
            track.peak_rq = curve.rq
        if not track.rq_hist or track.rq_hist[-1][1] != curve.rq:
            track.rq_hist.append((slot, curve.rq))
            if len(track.rq_hist) > 120:
                del track.rq_hist[: len(track.rq_hist) - 120]
    for mint, pos in state.positions.items():
        track = track_for(mint, slot)
        if pos.cost > track.max_held_cost:
            track.max_held_cost = pos.cost
    for mint, track in tracks.items():
        if track.max_held_cost >= MIN_BUY and mint not in state.positions and not state.has_pending_sell(mint):
            if mint in books or track.max_held_cost > 0:
                qualified.add(mint)


def flow_net(track, count):
    return sum(item[1] for item in track.flow[-count:])


def flow_buyers(track, count):
    seen = set()
    for item in track.flow[-count:]:
        if item[1] > 0 and item[2]:
            seen.add(item[2])
    return len(seen)


def rq_ago(track, steps):
    if len(track.rq_hist) <= steps:
        return track.rq_hist[0][1] if track.rq_hist else 0
    return track.rq_hist[-1 - steps][1]


def stake_scale(state):
    equity = state.equity()
    if equity > peak_equity[0]:
        peak_equity[0] = equity
    if peak_equity[0] <= 0:
        return 1.0
    drawdown = 1.0 - equity / peak_equity[0]
    if drawdown > 0.30:
        return 0.0
    if drawdown > 0.20:
        return 0.5
    if drawdown > 0.12:
        return 0.75
    return 1.0


def sell_all(state, mint, orders):
    pos = state.positions.get(mint)
    if pos is None or pos.tokens <= 0 or state.has_pending_sell(mint):
        return False
    orders.append({
        "side": "sell", "mint": mint,
        "token_amount": pos.tokens, "max_slippage_bps": SELL_SLIPPAGE_BPS,
    })
    return True


def exits(state, orders):
    slot = state.slot
    for mint in list(state.positions):
        pos = state.positions[mint]
        book = books.get(mint)
        if book is None:
            book = Book("C", slot, state.curves[mint].rq if mint in state.curves else 0)
            books[mint] = book
        value = state.liquidation(mint, pos.tokens)
        if value > book.peak_value:
            book.peak_value = value
        spent = pos.cost if pos.cost > 0 else 1
        held = slot - book.entry_slot
        track = tracks.get(mint)
        curve = state.curves.get(mint)
        leave = False
        if curve is not None and curve.finished:
            leave = True
        elif book.tier == "A":
            if value >= spent * (10_000 + A_TP_BPS) // 10_000:
                leave = True
            elif value <= spent * (10_000 - A_SL_BPS) // 10_000:
                leave = True
            elif held >= A_MAX_HOLD:
                leave = True
            elif track is not None and track.creator_sold:
                leave = True
            elif track is not None and flow_net(track, 12) < -500_000_000 and value < spent:
                leave = True
        elif book.tier == "B":
            if value >= spent * (10_000 + B_TP_BPS) // 10_000:
                leave = True
            elif value <= spent * (10_000 - B_SL_BPS) // 10_000:
                leave = True
            elif book.peak_value >= spent * (10_000 + B_TRAIL_ARM_BPS) // 10_000 \
                    and value <= book.peak_value * (10_000 - B_TRAIL_BPS) // 10_000:
                leave = True
            elif held >= B_MAX_HOLD:
                leave = True
            elif track is not None and flow_net(track, 15) < B_SELL_PRESSURE:
                leave = True
        else:  # C probes
            if value >= spent * (10_000 + C_TP_BPS) // 10_000:
                leave = True
            elif value <= spent * (10_000 - C_SL_BPS) // 10_000:
                leave = True
            elif held >= C_MAX_HOLD:
                leave = True
            elif track is not None and flow_net(track, 10) < 0:
                leave = True
        if leave and sell_all(state, mint, orders):
            books.pop(mint, None)


def try_buy(state, mint, want, orders, budget):
    """Queue one buy of at most ``want`` lamports. Returns lamports queued."""
    cap = state.buy_cap(mint)
    if cap < MIN_BUY:
        return 0
    free = state.free_cash() - budget[0] - CASH_BUFFER
    amount = min(want, cap, free)
    if amount < MIN_BUY:
        return 0
    orders.append({
        "side": "buy", "mint": mint,
        "quote_lamports": amount, "max_slippage_bps": BUY_SLIPPAGE_BPS,
    })
    budget[0] += amount + state.tx_fee()
    return amount


def adds(state, orders, budget):
    slot = state.slot
    for mint in list(state.positions):
        book = books.get(mint)
        if book is None or state.has_pending_sell(mint):
            continue
        pos = state.positions[mint]
        curve = state.curves.get(mint)
        if curve is None or curve.finished:
            continue
        committed = pos.cost + state.pending_buy_total(mint)
        if book.tier == "A":
            age = slot - curve.born_slot if curve.born_slot is not None else 10_000
            if age <= A_ADD_UNTIL_AGE and committed < A_TARGET:
                if try_buy(state, mint, A_TARGET - committed, orders, budget):
                    book.adds += 1
        elif book.tier == "B":
            track = tracks.get(mint)
            value = state.liquidation(mint, pos.tokens)
            healthy = value >= pos.cost * 97 // 100
            rising = curve.rq > rq_ago(track, 8) if track is not None else False
            target = B_COMP_TARGET if curve.rq >= B_COMP_RQ_MIN else B_DIP_TARGET
            if healthy and rising and committed < target and book.adds < 10:
                if try_buy(state, mint, target - committed, orders, budget):
                    book.adds += 1


def b_candidates(state):
    slot = state.slot
    found = []
    for mint, curve in state.curves.items():
        if curve.finished or mint in state.positions or state.pending_buy_total(mint) > 0:
            continue
        track = tracks.get(mint)
        if track is None or track.b_entries >= 4 or slot - track.last_b_slot < 80:
            continue
        if track.peak_rq < B_PEAK_MIN or curve.trades < B_MIN_TRADES:
            continue
        if len(track.buyers) < B_MIN_BUYERS:
            continue
        net15 = flow_net(track, 15)
        if curve.rq >= B_COMP_RQ_MIN and net15 > 0 and curve.rq >= rq_ago(track, 8):
            found.append((2, curve.rq, mint, B_COMP_TARGET))
            continue
        if curve.rq >= B_DIP_RQ_MIN and track.peak_rq > 0:
            depth_bps = (track.peak_rq - curve.rq) * 10_000 // track.peak_rq
            if B_DIP_DEPTH_MIN <= depth_bps <= B_DIP_DEPTH_MAX \
                    and net15 > 300_000_000 and flow_buyers(track, 15) >= 3 \
                    and curve.rq * 100 >= rq_ago(track, 3) * 99:
                found.append((1, net15, mint, B_DIP_TARGET))
    found.sort(key=lambda item: (-item[0], -item[1], item[2]))
    return found


def a_candidates(state):
    slot = state.slot
    found = []
    for mint, curve in state.curves.items():
        if curve.finished or curve.born_slot is None:
            continue
        if mint in state.positions or state.pending_buy_total(mint) > 0:
            continue
        age = slot - curve.born_slot
        if age < 0 or age > A_MAX_AGE:
            continue
        track = tracks.get(mint)
        if track is None or track.a_done or track.creator_sold:
            continue
        if not (A_CREATOR_MIN <= track.creator_buy <= A_CREATOR_MAX):
            continue
        if not (A_RQ_MIN <= curve.rq <= A_RQ_MAX):
            continue
        if curve.trades < A_MIN_TRADES:
            continue
        buyers = len(track.buyers - ({track.creator} if track.creator else set()))
        if buyers < A_MIN_BUYERS:
            continue
        if flow_net(track, 12) <= 0:
            continue
        found.append((buyers * 1_000_000_000 + curve.rq, mint))
    found.sort(key=lambda item: (-item[0], item[1]))
    return found


def c_candidates(state, urgent, desperate=False):
    found = []
    min_buyers = 1 if desperate else (2 if urgent else C_MIN_BUYERS)
    min_rq = 1_000_000_000 if desperate else (800_000_000 if urgent else C_RQ_MIN)
    min_trades = 1 if desperate else (2 if urgent else C_MIN_TRADES)
    for mint, curve in state.curves.items():
        if curve.finished or mint in state.positions or state.pending_buy_total(mint) > 0:
            continue
        if mint in qualified:
            continue
        track = tracks.get(mint)
        if track is None or track.c_done:
            continue
        if curve.rq < min_rq or curve.trades < min_trades:
            continue
        if len(track.buyers) < min_buyers:
            continue
        net = flow_net(track, 12)
        if net < 0 and not urgent and not desperate:
            continue
        if net < (-500_000_000 if desperate else -300_000_000):
            continue
        found.append((net, mint))
    found.sort(key=lambda item: (-item[0], item[1]))
    return found


def entries(state, orders, budget, scale):
    slot = state.slot
    slots = state.max_positions - state.open_count()
    if slots <= 0:
        return
    in_flight_buys = sum(1 for o in orders if o["side"] == "buy")

    def room(reserve=0):
        used = sum(1 for o in orders if o["side"] == "buy") - in_flight_buys
        return slots - used > reserve

    if scale > 0:
        for _kind, _score, mint, target in b_candidates(state):
            if not room():
                break
            want = int(target * scale)
            if try_buy(state, mint, want, orders, budget):
                curve = state.curves[mint]
                books[mint] = Book("B", slot, curve.rq)
                track = tracks[mint]
                track.b_entries += 1
                track.last_b_slot = slot
        for _score, mint in a_candidates(state):
            if not room():
                break
            want = int(A_TARGET * scale)
            if try_buy(state, mint, want, orders, budget):
                curve = state.curves[mint]
                books[mint] = Book("A", slot, curve.rq)
                tracks[mint].a_done = True

    banked = len(qualified)
    for mint, pos in state.positions.items():
        if pos.cost >= MIN_BUY and mint not in qualified:
            banked += 1
    if banked < C_GOAL:
        elapsed = slot - (state.first_slot or slot)
        urgent = (len(state.curves) >= 18 and len(qualified) < 12) \
            or (elapsed > 1_500 and len(qualified) < 16) \
            or (elapsed > 3_000 and len(qualified) < 20)
        reserve = 0 if urgent else 1
        desperate = elapsed > 3_200 and len(qualified) < 20
        for _net, mint in c_candidates(state, urgent, desperate):
            if not room(reserve=reserve):
                break
            if try_buy(state, mint, C_STAKE, orders, budget):
                curve = state.curves[mint]
                books[mint] = Book("C", slot, curve.rq)
                tracks[mint].c_done = True


def on_batch(state, batch):
    observe(state, batch)
    orders = []
    budget = [0]
    exits(state, orders)
    scale = stake_scale(state)
    if scale > 0:
        adds(state, orders, budget)
    entries(state, orders, budget, scale)
    return orders[: state.max_orders]


if __name__ == "__main__":
    replaywire.serve(on_batch)
