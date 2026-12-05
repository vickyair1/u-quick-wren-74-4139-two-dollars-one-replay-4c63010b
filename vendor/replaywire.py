"""Minimal wire layer for the agent-fun/replay/v2 paper-trading protocol.

Written from the protocol schema: newline-delimited JSON on stdin/stdout.
The harness sends one ``hello``, then ``batch`` messages, then ``done``;
the bot answers every batch with exactly one ``reply`` line echoing the
batch ``seq``. All u64 quantities travel as decimal strings.

The layer keeps a small amount of bookkeeping (cash, positions, curve
reserves, orders still in flight) so strategy code can ask simple
questions instead of re-parsing messages. It is deliberately forgiving:
a malformed order is dropped rather than crashing the run, and a
strategy exception degrades to an empty reply for that batch. A bot
that stays alive and answers every batch can still be ranked; a bot
that dies cannot.

Determinism: nothing here reads a clock, the environment, or any
random source. Client ids are a plain counter.
"""

import json
import sys

SOL = 1_000_000_000
BPS = 10_000
MAX_REPLY_BYTES = 65_536


def _num(value, default=0):
    """Coerce a u64-ish JSON value (string or int) to int."""
    if type(value) is int:
        return value
    if isinstance(value, str):
        try:
            return int(value)
        except ValueError:
            return default
    return default


def _vq(msg):
    return _num(msg.get("virtual_quote_reserves", msg.get("virtual_sol_reserves", 0)))


def _rq(msg):
    return _num(msg.get("real_quote_reserves", msg.get("real_sol_reserves", 0)))


class Curve:
    __slots__ = ("mint", "born_slot", "vt", "vq", "rt", "rq", "seen_slot", "trades", "finished")

    def __init__(self, mint, born_slot, slot):
        self.mint = mint
        self.born_slot = born_slot
        self.vt = 0
        self.vq = 0
        self.rt = 0
        self.rq = 0
        self.seen_slot = slot
        self.trades = 0
        self.finished = False

    def apply_reserves(self, msg, slot):
        self.vt = _num(msg.get("virtual_token_reserves", 0))
        self.vq = _vq(msg)
        self.rt = _num(msg.get("real_token_reserves", 0))
        self.rq = _rq(msg)
        self.seen_slot = slot


class Position:
    __slots__ = ("tokens", "cost")

    def __init__(self, tokens, cost):
        self.tokens = tokens
        self.cost = cost


class State:
    def __init__(self, hello):
        self.hello = hello
        self.seq = -1
        self.slot = -1
        self.first_slot = None
        self.cash = _num((hello.get("capital") or {}).get("lamports", 0))
        self.positions = {}
        self.curves = {}
        self.in_flight = {}
        self._counter = 0
        fees = hello.get("fees") or {}
        self._tx_fee = _num(fees.get("base_fee_lamports", 0)) + _num(fees.get("priority_fee_lamports", 0))
        self.fee_bps = _num(fees.get("protocol_bps_fallback", 95)) + _num(fees.get("creator_bps_fallback", 30))
        caps = hello.get("caps") or {}
        self.max_positions = int(caps.get("max_open_positions", 5))
        self.max_orders = int(caps.get("max_orders_per_batch", 16))
        self.cap_bps = int(caps.get("max_order_bps_of_real_reserve", 100))

    # -- derived views -------------------------------------------------
    def tx_fee(self):
        return self._tx_fee

    def buy_cap(self, mint):
        curve = self.curves.get(mint)
        if curve is None or curve.finished:
            return 0
        return curve.rq * self.cap_bps // BPS

    def pending_buy_total(self, mint):
        total = 0
        for order in self.in_flight.values():
            if order["side"] == "buy" and order["mint"] == mint:
                total += int(order["quote_lamports"])
        return total

    def has_pending_sell(self, mint):
        for order in self.in_flight.values():
            if order["side"] == "sell" and order["mint"] == mint:
                return True
        return False

    def open_count(self):
        mints = set(self.positions)
        for order in self.in_flight.values():
            if order["side"] == "buy":
                mints.add(order["mint"])
        return len(mints)

    def free_cash(self):
        free = self.cash
        for order in self.in_flight.values():
            free -= self._tx_fee
            if order["side"] == "buy":
                free -= int(order["quote_lamports"])
        return free

    def liquidation(self, mint, tokens):
        """Net lamports a full sell of ``tokens`` would return right now."""
        curve = self.curves.get(mint)
        if curve is None or tokens <= 0 or curve.vt <= 0:
            return 0
        gross = tokens * curve.vq // (curve.vt + tokens)
        net = gross - (gross * self.fee_bps + BPS - 1) // BPS - self._tx_fee
        return net if net > 0 else 0

    def equity(self):
        total = self.cash
        for mint, pos in self.positions.items():
            total += self.liquidation(mint, pos.tokens)
        return total

    # -- message folding ------------------------------------------------
    def _curve(self, mint, born_slot, slot):
        curve = self.curves.get(mint)
        if curve is None:
            curve = Curve(mint, born_slot, slot)
            self.curves[mint] = curve
        return curve

    def apply_batch(self, batch):
        self.seq = int(batch.get("seq", self.seq + 1))
        self.slot = int(batch.get("slot", self.slot))
        if self.first_slot is None:
            self.first_slot = self.slot
        for fill in batch.get("fills") or []:
            if isinstance(fill, dict):
                self.in_flight.pop(fill.get("client_id"), None)
        account = batch.get("account") or {}
        if "cash_lamports" in account:
            self.cash = _num(account.get("cash_lamports", self.cash))
        positions = {}
        for row in account.get("positions") or []:
            if not isinstance(row, dict):
                continue
            tokens = _num(row.get("token_amount", 0))
            if tokens > 0 and isinstance(row.get("mint"), str):
                positions[row["mint"]] = Position(tokens, _num(row.get("cost_lamports", 0)))
        self.positions = positions
        for mark in batch.get("marks") or []:
            if not isinstance(mark, dict) or not isinstance(mark.get("mint"), str):
                continue
            slot = int(mark.get("slot", self.slot))
            curve = self._curve(mark["mint"], None, slot)
            if slot >= curve.seen_slot:
                curve.apply_reserves(mark, slot)
        for event in batch.get("events") or []:
            if not isinstance(event, dict) or not isinstance(event.get("mint"), str):
                continue
            slot = int(event.get("slot", self.slot))
            kind = event.get("event")
            if kind == "CreateEvent":
                curve = self._curve(event["mint"], slot, slot)
                curve.born_slot = slot
                curve.apply_reserves(event, slot)
                curve.rq = 0
            elif kind == "TradeEvent":
                curve = self._curve(event["mint"], None, slot)
                curve.apply_reserves(event, slot)
                curve.trades += 1
            elif kind == "CompleteEvent":
                curve = self._curve(event["mint"], None, slot)
                curve.finished = True

    # -- reply building ---------------------------------------------------
    def _next_id(self):
        self._counter += 1
        return "w%d" % self._counter

    def build_reply(self, raw_orders):
        orders = []
        if isinstance(raw_orders, (list, tuple)):
            for raw in raw_orders:
                if len(orders) >= self.max_orders:
                    break
                order = self._clean(raw)
                if order is not None:
                    orders.append(order)
        for order in orders:
            self.in_flight[order["client_id"]] = order
        return json.dumps(
            {"type": "reply", "seq": self.seq, "orders": orders},
            separators=(",", ":"),
            ensure_ascii=False,
        )

    def _clean(self, raw):
        if not isinstance(raw, dict):
            return None
        side = raw.get("side")
        mint = raw.get("mint")
        if side not in ("buy", "sell") or not isinstance(mint, str) or not (32 <= len(mint) <= 44):
            return None
        bps = raw.get("max_slippage_bps", 0)
        if type(bps) is not int:
            return None
        bps = 0 if bps < 0 else (BPS if bps > BPS else bps)
        amount = _num(raw.get("quote_lamports" if side == "buy" else "token_amount", 0))
        if amount <= 0:
            return None
        order = {"side": side, "client_id": self._next_id(), "mint": mint}
        order["quote_lamports" if side == "buy" else "token_amount"] = str(amount)
        order["max_slippage_bps"] = bps
        return order


def serve(handler):
    """Run the protocol loop until ``done``. ``handler(state, batch)``
    returns a list of order dicts (buy: quote_lamports, sell: token_amount)."""
    state = None
    out = sys.stdout
    for raw in sys.stdin.buffer:
        line = raw.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except ValueError:
            continue
        if not isinstance(msg, dict):
            continue
        kind = msg.get("type")
        if kind == "hello":
            state = State(msg)
        elif kind == "batch" and state is not None:
            try:
                state.apply_batch(msg)
            except Exception:
                pass
            try:
                orders = handler(state, msg)
            except Exception:
                orders = []
            text = state.build_reply(orders)
            if len(text.encode("utf-8")) > MAX_REPLY_BYTES:
                text = state.build_reply([])
            out.write(text + "\n")
            out.flush()
        elif kind == "done":
            return state
    return state
