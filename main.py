#!/usr/bin/env python3
"""Tidegate Momentum Rotation.

Selective momentum rotation for pump.fun bonding-curve replay
(agent-fun/replay/v2).  The bot waits for a coin to prove itself --
enough trades, enough distinct buyers, buy-dominated recent flow, a
price that is already rising but not exhausted, and a real quote
reserve large enough to matter -- then takes a fee-aware position in
one of five slots and manages it with six exit rules.

Design inventory (counts are load-bearing, not decoration):
  * 1 per-coin tape tracker (create slot, trades, unique buyers and
    sellers, buy/sell SOL volume, last-40-trade window, reserves,
    price, first price, peak price, last-trade slot, complete flag)
  * 10 entry gates that must all pass before a buy is considered
  * 1 momentum score ranking candidates when slots are scarce
  * 5 position slots, size band 0.12-0.34 SOL scaled by score and
    capped at 0.88% of the coin's real quote reserve
  * 6 exit rules: hard stop, trailing stop, take profit, time stop,
    flow reversal, inactivity
  * 3 portfolio guards: 50-buy global budget, two-step drawdown
    brake, late-window gate relaxation toward the 20-coin guardrail
  * deterministic wire handling: hello/batch/done JSON lines on
    stdin, exactly one reply line per batch echoing seq, orders with
    side/mint/amount/max_slippage_bps/client_id, u64 amounts as
    decimal strings, diagnostics to stderr only

Friction math drives selectivity: each side pays roughly 125 bps in
protocol/creator fees plus 0.000105 SOL of transaction fee per sent
order, so a round trip needs roughly a 3% favourable move before it
earns anything.  Spraying small buys at every new coin is fee food;
waiting for proven flow and sizing up is the whole edge.
"""

import json
import math
import sys
from collections import deque

LAMPORTS_PER_SOL = 1_000_000_000

# --- sizing / portfolio constants -------------------------------------
MAX_OPEN_POSITIONS = 5
MAX_ORDERS_PER_BATCH = 16
GLOBAL_BUY_BUDGET = 50          # fewer, larger, proven trades only
SIZE_MIN_SOL = 0.12
SIZE_MAX_SOL = 0.34
SIZE_FLOOR_SOL = 0.05          # never send a buy smaller than this
RESERVE_CAP_FRACTION = 0.0088  # 0.88% of real quote reserve (< 1% cap)
BUY_SLIPPAGE_BPS = 900
SELL_SLIPPAGE_BPS = 1200
TX_FEE_LAMPORTS = 105_000

# --- entry gate thresholds --------------------------------------------
AGE_MIN_SLOTS = 80
AGE_MAX_SLOTS = 1500
MIN_TRADES = 36
MIN_UNIQUE_BUYERS = 20
MIN_RECENT_BUY_SHARE = 0.75
PRICE_GAIN_MIN = 1.45          # price vs first price: at least +45%
PRICE_GAIN_MAX = 2.40          # ... and at most +140%
RESERVE_MIN_SOL = 8.0
RESERVE_MAX_SOL = 35.0
RECENT_ACTIVITY_SLOTS = 25
RECENT_WINDOW_TRADES = 40

# --- exit thresholds ---------------------------------------------------
HARD_STOP = 0.90               # -10% vs entry price
TRAIL_ARM = 1.25               # trailing stop arms at +25% peak
TRAIL_FACTOR = 0.80            # exit if price <= peak * 0.80
TAKE_PROFIT = 2.20             # +120% full exit; let winners run
TIME_STOP_SLOTS = 1500
FLOW_REVERSAL_SELL_SHARE = 0.62
FLOW_REVERSAL_MIN_TRADES = 8
FLOW_REVERSAL_PRICE_CAP = 1.02
INACTIVITY_SLOTS = 500

# --- drawdown brake ----------------------------------------------------
BRAKE_HALVE_SOL = 8.6          # equity below this: halve new sizes
BRAKE_STOP_SOL = 7.8           # equity below this: no new buys

# --- late-window relaxation (20-coin guardrail safety) -----------------
RELAX_AFTER_SLOTS = 120_000
RELAX_TARGET_BUYS = 24


def to_int(value, default=0):
    """Defensively coerce a u64 decimal string / number to int."""
    try:
        if value is None:
            return default
        if isinstance(value, bool):
            return int(value)
        if isinstance(value, int):
            return value
        if isinstance(value, float):
            return int(value)
        text = str(value).strip()
        if not text:
            return default
        return int(float(text)) if ("." in text or "e" in text.lower()) else int(text)
    except (ValueError, OverflowError):
        return default


def price_from_reserves(virtual_quote, virtual_token):
    """Bonding-curve price in lamports per token unit, or None."""
    if virtual_quote > 0 and virtual_token > 0:
        return virtual_quote / virtual_token
    return None


class CoinTape:
    """Everything the bot remembers about one mint's tape."""

    __slots__ = (
        "mint", "first_slot", "create_slot", "trades", "buyers",
        "sellers", "buy_sol", "sell_sol", "window", "price",
        "first_price", "peak_price", "real_quote", "real_token",
        "last_trade_slot", "complete",
    )

    def __init__(self, mint, slot):
        self.mint = mint
        self.first_slot = slot
        self.create_slot = None
        self.trades = 0
        self.buyers = set()
        self.sellers = set()
        self.buy_sol = 0
        self.sell_sol = 0
        # last trades as (slot, is_buy, sol_lamports, user, price)
        self.window = deque(maxlen=RECENT_WINDOW_TRADES)
        self.price = None
        self.first_price = None
        self.peak_price = None
        self.real_quote = 0
        self.real_token = 0
        self.last_trade_slot = slot
        self.complete = False

    def note_reserves(self, virtual_token, virtual_quote,
                      real_token, real_quote):
        if real_quote:
            self.real_quote = real_quote
        if real_token:
            self.real_token = real_token
        price = price_from_reserves(virtual_quote, virtual_token)
        if price is not None:
            self.price = price
            if self.first_price is None:
                self.first_price = price
            if self.peak_price is None or price > self.peak_price:
                self.peak_price = price
        return price

    def recent_flow(self):
        """(buy share of recent SOL volume, recent trade count)."""
        buy = 0
        sell = 0
        for _slot, is_buy, sol, _user, _price in self.window:
            if is_buy:
                buy += sol
            else:
                sell += sol
        total = buy + sell
        if total <= 0:
            return 0.0, len(self.window)
        return buy / total, len(self.window)

    def recent_price_change(self):
        """Price now vs ~20 trades ago (or window start); ratio."""
        if self.price is None or not self.window:
            return 1.0
        idx = max(0, len(self.window) - 21)
        old_price = self.window[idx][4]
        if old_price is None or old_price <= 0:
            return 1.0
        return self.price / old_price


class HeldPosition:
    """Entry bookkeeping for one open position."""

    __slots__ = ("mint", "entry_slot", "entry_price", "peak_price",
                 "cost_lamports")

    def __init__(self, mint, entry_slot, entry_price, cost_lamports):
        self.mint = mint
        self.entry_slot = entry_slot
        self.entry_price = entry_price
        self.peak_price = entry_price
        self.cost_lamports = cost_lamports


class TidegateBot:
    """Stateful strategy: tape in, orders out, one batch at a time."""

    def __init__(self):
        self.capital_lamports = 10 * LAMPORTS_PER_SOL
        self.max_open = MAX_OPEN_POSITIONS
        self.max_orders = MAX_ORDERS_PER_BATCH
        self.tapes = {}            # mint -> CoinTape
        self.held = {}             # mint -> HeldPosition
        self.pending_buys = {}     # mint -> lamports committed
        self.pending_sells = set() # mints with a sell in flight
        self.pending_meta = {}     # client_id -> (side, mint, slot, price, lamports)
        self.ever_bought = set()   # one trade per coin, ever
        self.buys_sent = 0
        self.order_counter = 0
        self.first_batch_slot = None
        self.peak_equity = float(self.capital_lamports)

    # ------------------------------------------------------------------
    # wire input
    # ------------------------------------------------------------------
    def on_hello(self, msg):
        capital = msg.get("capital") or {}
        lamports = to_int(capital.get("lamports"), 0)
        if lamports > 0:
            self.capital_lamports = lamports
            self.peak_equity = float(lamports)
        caps = msg.get("caps") or {}
        max_open = to_int(caps.get("max_open_positions"), 0)
        if max_open > 0:
            self.max_open = min(max_open, MAX_OPEN_POSITIONS)
        max_orders = to_int(caps.get("max_orders_per_batch"), 0)
        if max_orders > 0:
            self.max_orders = min(max_orders, MAX_ORDERS_PER_BATCH)

    def tape_for(self, mint, slot):
        tape = self.tapes.get(mint)
        if tape is None:
            tape = CoinTape(mint, slot)
            self.tapes[mint] = tape
        return tape

    def ingest_event(self, event, batch_slot):
        if not isinstance(event, dict):
            return
        mint = event.get("mint")
        if not mint or not isinstance(mint, str):
            return
        kind = str(event.get("event") or event.get("type") or "")
        slot = to_int(event.get("slot"), batch_slot)
        tape = self.tape_for(mint, slot)
        virtual_token = to_int(event.get("virtual_token_reserves"))
        virtual_quote = to_int(event.get("virtual_quote_reserves"))
        real_token = to_int(event.get("real_token_reserves"))
        real_quote = to_int(event.get("real_quote_reserves"))

        if "Create" in kind:
            tape.create_slot = slot
            tape.first_slot = slot
            tape.note_reserves(virtual_token, virtual_quote,
                               real_token, real_quote)
        elif "Complete" in kind:
            tape.complete = True
            tape.note_reserves(virtual_token, virtual_quote,
                               real_token, real_quote)
        elif "Trade" in kind or "is_buy" in event:
            is_buy = bool(event.get("is_buy"))
            sol = to_int(event.get("sol_amount"))
            user = str(event.get("user") or "")
            price = tape.note_reserves(virtual_token, virtual_quote,
                                       real_token, real_quote)
            tape.trades += 1
            tape.last_trade_slot = slot
            if is_buy:
                tape.buy_sol += sol
                if user:
                    tape.buyers.add(user)
            else:
                tape.sell_sol += sol
                if user:
                    tape.sellers.add(user)
            tape.window.append((slot, is_buy, sol, user, price))
        else:
            # Unknown event shape: still harvest any reserves present.
            tape.note_reserves(virtual_token, virtual_quote,
                               real_token, real_quote)

    def ingest_mark(self, mark, batch_slot):
        if not isinstance(mark, dict):
            return
        mint = mark.get("mint")
        if not mint or not isinstance(mint, str):
            return
        slot = to_int(mark.get("slot"), batch_slot)
        tape = self.tape_for(mint, slot)
        tape.note_reserves(
            to_int(mark.get("virtual_token_reserves")),
            to_int(mark.get("virtual_quote_reserves")),
            to_int(mark.get("real_token_reserves")),
            to_int(mark.get("real_quote_reserves")),
        )

    def ingest_fill(self, fill, batch_slot):
        if not isinstance(fill, dict):
            return
        client_id = str(fill.get("client_id") or "")
        meta = self.pending_meta.pop(client_id, None)
        mint = fill.get("mint") or (meta[1] if meta else None)
        side = str(fill.get("side") or (meta[0] if meta else ""))
        status = str(fill.get("status") or "").lower()
        if not mint:
            return
        filled = status in ("filled", "fill", "success", "ok", "executed")
        if side == "buy":
            self.pending_buys.pop(mint, None)
            if filled and mint not in self.held:
                decision_price = meta[3] if meta else None
                tape = self.tapes.get(mint)
                entry_price = decision_price
                if entry_price is None and tape is not None:
                    entry_price = tape.price
                cost = to_int(fill.get("quote_lamports")
                              or fill.get("sol_amount")
                              or (meta[4] if meta else 0))
                self.held[mint] = HeldPosition(
                    mint, batch_slot, entry_price, cost)
        elif side == "sell":
            self.pending_sells.discard(mint)
            if filled:
                self.held.pop(mint, None)

    # ------------------------------------------------------------------
    # portfolio accounting
    # ------------------------------------------------------------------
    def equity_lamports(self, cash, positions):
        """Cash plus positions valued by price ratio vs entry price.

        Valuing by cost * price/entry_price avoids unit confusion in
        the reserves ratio; it tracks mark-to-market closely enough
        for the drawdown brake.
        """
        total = float(cash)
        for pos in positions:
            mint = pos.get("mint")
            cost = to_int(pos.get("cost_lamports"))
            held = self.held.get(mint)
            tape = self.tapes.get(mint)
            if (held is not None and held.entry_price
                    and tape is not None and tape.price):
                total += cost * (tape.price / held.entry_price)
            else:
                total += cost
        return total

    # ------------------------------------------------------------------
    # entry logic
    # ------------------------------------------------------------------
    def momentum_score(self, tape):
        buy_share, _n = tape.recent_flow()
        gain = 1.0
        if tape.price and tape.first_price:
            gain = tape.price / tape.first_price
        momentum = min(max(gain - 1.0, 0.0), 2.0) / 2.0
        reserve_sol = tape.real_quote / LAMPORTS_PER_SOL
        reserve_term = min(math.log1p(max(reserve_sol, 0.0)) / math.log(71.0), 1.0)
        buyer_term = min(len(tape.buyers) / 30.0, 1.0)
        recent_term = min(max(tape.recent_price_change() - 1.0, 0.0), 0.6) / 0.6
        return (0.34 * buy_share + 0.24 * momentum + 0.16 * buyer_term
                + 0.14 * reserve_term + 0.12 * recent_term)

    def passes_gates(self, tape, slot, relaxed):
        if tape.complete or tape.price is None or tape.first_price is None:
            return False
        origin = tape.create_slot if tape.create_slot is not None else tape.first_slot
        age = slot - origin
        if age < AGE_MIN_SLOTS or age > AGE_MAX_SLOTS:
            return False
        min_trades = 8 if relaxed else MIN_TRADES
        min_buyers = 5 if relaxed else MIN_UNIQUE_BUYERS
        min_share = 0.55 if relaxed else MIN_RECENT_BUY_SHARE
        if tape.trades < min_trades:
            return False
        if len(tape.buyers) < min_buyers:
            return False
        buy_share, _n = tape.recent_flow()
        if buy_share < min_share:
            return False
        gain = tape.price / tape.first_price
        gain_min = 1.08 if relaxed else PRICE_GAIN_MIN
        if gain < gain_min or gain > PRICE_GAIN_MAX:
            return False
        if tape.recent_price_change() <= 1.0:
            return False
        reserve_sol = tape.real_quote / LAMPORTS_PER_SOL
        reserve_min = 1.5 if relaxed else RESERVE_MIN_SOL
        if reserve_sol < reserve_min or reserve_sol > RESERVE_MAX_SOL:
            return False
        if slot - tape.last_trade_slot > RECENT_ACTIVITY_SLOTS:
            return False
        return True

    def size_for(self, tape, score, free_cash, brake_factor):
        band = SIZE_MIN_SOL + (SIZE_MAX_SOL - SIZE_MIN_SOL) * min(max(score, 0.0), 1.0)
        lamports = int(band * LAMPORTS_PER_SOL * brake_factor)
        reserve_cap = int(tape.real_quote * RESERVE_CAP_FRACTION)
        lamports = min(lamports, reserve_cap)
        # Keep a fee cushion so the order itself never overdraws cash.
        lamports = min(lamports, free_cash - 2 * TX_FEE_LAMPORTS)
        return lamports

    # ------------------------------------------------------------------
    # exit logic
    # ------------------------------------------------------------------
    def exit_reason(self, mint, held, tape, slot):
        if tape is None or tape.price is None or not held.entry_price:
            # No price: only the inactivity clock can still fire.
            if tape is not None and slot - tape.last_trade_slot > INACTIVITY_SLOTS:
                return "inactivity"
            return None
        price = tape.price
        if price > held.peak_price:
            held.peak_price = price
        ratio = price / held.entry_price
        if ratio <= HARD_STOP:
            return "hard_stop"
        if ratio >= TAKE_PROFIT:
            return "take_profit"
        if (held.peak_price >= held.entry_price * TRAIL_ARM
                and price <= held.peak_price * TRAIL_FACTOR):
            return "trailing_stop"
        buy_share, recent_n = tape.recent_flow()
        sell_share = 1.0 - buy_share
        if (recent_n >= FLOW_REVERSAL_MIN_TRADES
                and sell_share >= FLOW_REVERSAL_SELL_SHARE
                and ratio < FLOW_REVERSAL_PRICE_CAP):
            return "flow_reversal"
        if slot - held.entry_slot > TIME_STOP_SLOTS:
            return "time_stop"
        if slot - tape.last_trade_slot > INACTIVITY_SLOTS:
            return "inactivity"
        return None

    # ------------------------------------------------------------------
    # one batch
    # ------------------------------------------------------------------
    def next_client_id(self, side):
        self.order_counter += 1
        return "tg-%s-%d" % (side, self.order_counter)

    def on_batch(self, msg):
        slot = to_int(msg.get("slot"), 0)
        if self.first_batch_slot is None:
            self.first_batch_slot = slot
        for event in msg.get("events") or []:
            self.ingest_event(event, slot)
        for mark in msg.get("marks") or []:
            self.ingest_mark(mark, slot)
        for fill in msg.get("fills") or []:
            self.ingest_fill(fill, slot)

        account = msg.get("account") or {}
        cash = to_int(account.get("cash_lamports"), self.capital_lamports)
        positions = [p for p in (account.get("positions") or [])
                     if isinstance(p, dict) and p.get("mint")]
        position_mints = {p["mint"] for p in positions}

        # Reconcile held bookkeeping with the authoritative account:
        # a position that vanished was sold; a position we never saw
        # fill gets adopted at the current tape price.
        for mint in list(self.held):
            if mint not in position_mints and mint not in self.pending_buys:
                del self.held[mint]
        for pos in positions:
            mint = pos["mint"]
            if mint not in self.held:
                tape = self.tapes.get(mint)
                self.held[mint] = HeldPosition(
                    mint, slot, tape.price if tape else None,
                    to_int(pos.get("cost_lamports")))

        orders = []

        # --- exits first: freeing a slot beats opening a new one ---
        for pos in sorted(positions, key=lambda p: p["mint"]):
            if len(orders) >= self.max_orders:
                break
            mint = pos["mint"]
            if mint in self.pending_sells:
                continue
            held = self.held.get(mint)
            if held is None:
                continue
            reason = self.exit_reason(mint, held, self.tapes.get(mint), slot)
            if reason is None:
                continue
            token_amount = to_int(pos.get("token_amount"))
            if token_amount <= 0:
                continue
            client_id = self.next_client_id("sell")
            orders.append({
                "side": "sell",
                "client_id": client_id,
                "mint": mint,
                "token_amount": str(token_amount),
                "max_slippage_bps": SELL_SLIPPAGE_BPS,
            })
            self.pending_sells.add(mint)
            self.pending_meta[client_id] = ("sell", mint, slot, None, 0)

        # --- entries ---
        equity = self.equity_lamports(cash, positions)
        if equity > self.peak_equity:
            self.peak_equity = equity
        brake_factor = 1.0
        if equity < BRAKE_STOP_SOL * LAMPORTS_PER_SOL:
            brake_factor = 0.0
        elif equity < BRAKE_HALVE_SOL * LAMPORTS_PER_SOL:
            brake_factor = 0.5

        free_slots = self.max_open - len(positions) - len(self.pending_buys)
        elapsed = slot - (self.first_batch_slot or slot)
        relaxed = (elapsed > RELAX_AFTER_SLOTS
                   and self.buys_sent < RELAX_TARGET_BUYS)

        if brake_factor > 0 and free_slots > 0 and self.buys_sent < GLOBAL_BUY_BUDGET:
            committed = sum(self.pending_buys.values())
            free_cash = cash - committed
            candidates = []
            for mint, tape in self.tapes.items():
                if mint in self.ever_bought or mint in position_mints:
                    continue
                if mint in self.pending_buys or mint in self.pending_sells:
                    continue
                if self.passes_gates(tape, slot, relaxed):
                    candidates.append((self.momentum_score(tape), mint, tape))
            # Deterministic ranking: score desc, mint asc tie-break.
            candidates.sort(key=lambda item: (-item[0], item[1]))
            for score, mint, tape in candidates:
                if free_slots <= 0 or len(orders) >= self.max_orders:
                    break
                if self.buys_sent >= GLOBAL_BUY_BUDGET:
                    break
                lamports = self.size_for(tape, score, free_cash, brake_factor)
                if lamports < int(SIZE_FLOOR_SOL * LAMPORTS_PER_SOL):
                    continue
                client_id = self.next_client_id("buy")
                orders.append({
                    "side": "buy",
                    "client_id": client_id,
                    "mint": mint,
                    "quote_lamports": str(lamports),
                    "max_slippage_bps": BUY_SLIPPAGE_BPS,
                })
                self.pending_buys[mint] = lamports
                self.pending_meta[client_id] = (
                    "buy", mint, slot, tape.price, lamports)
                self.ever_bought.add(mint)
                self.buys_sent += 1
                free_slots -= 1
                free_cash -= lamports + TX_FEE_LAMPORTS

        return orders[: self.max_orders]


def main():
    bot = TidegateBot()
    out = sys.stdout
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except ValueError:
            continue
        if not isinstance(msg, dict):
            continue
        msg_type = msg.get("type")
        if msg_type == "hello":
            try:
                bot.on_hello(msg)
            except Exception as exc:  # never die on hello
                print("hello error: %r" % (exc,), file=sys.stderr)
        elif msg_type == "batch":
            seq = msg.get("seq", 0)
            try:
                orders = bot.on_batch(msg)
            except Exception as exc:  # a bad batch must not kill the run
                print("batch error seq=%r: %r" % (seq, exc), file=sys.stderr)
                orders = []
            out.write(json.dumps(
                {"type": "reply", "seq": seq, "orders": orders}) + "\n")
            out.flush()
        elif msg_type == "done":
            break
        # Unknown message types are ignored by design.
    return 0


if __name__ == "__main__":
    sys.exit(main())
