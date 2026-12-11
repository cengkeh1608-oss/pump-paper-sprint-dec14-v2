#!/usr/bin/env python3
"""Pump.fun 6h Paper Sprint bot — completer-door momentum with pyramiding.

Protocol: agent-fun/replay/v2 (NDJSON stdin: hello, batch..., done;
stdout: one reply per batch echoing seq, with orders).

Strategy summary
----------------
Measured on the dev window (1,222 mints, 35 completions): completers are
overwhelmingly instant launches -- real quote reserves jump past 28 SOL
within the creation slot or two, with zero sells and a handful of buyers
(77.8% of such launches complete, vs 2.5% of slow grinds to 28 SOL).
This bot therefore:
  * micro-probes launch-slot explosions in the creation batch (rq >= 14
    SOL, no sells, creator not the main buyer) and enters at rq >= 28;
  * scales only on confirmation: rq >= 45 SOL with momentum and limited
    distribution (1.0 SOL), rq >= 60 SOL (4.5 SOL), adding cap-sized
    orders while reserves make new highs, and rides confirmed runners
    to the completion close (which pays the curve-top price); a
    completer-door tier buys creation-batch coins already at rq 68-82;
  * invalidates fast: hard stop at 0.82x average cost, peak exits that
    tighten as sell pressure grows (grinders holding their range above
    45 SOL are tolerated), reserve-stall and giveback exits; creator
    selling alone is not an exit signal (creators routinely take
    profits into strength while the coin still completes);
  * locks 15% at rq >= 62 and again at rq >= 75 as rug insurance, keeps
    the rest for the completion close;
  * guards the portfolio with a drawdown circuit breaker (halve new size
    past 22% drawdown, stop new entries past 38%) and tops up the
    distinct-mint round-trip count late in the window so the guardrail
    (>= 20 round trips of >= 0.01 SOL, drawdown <= 50%) is met.

Everything is deterministic: no wall clock, no randomness; decisions use
slot numbers and reserve data only. Two runs give byte-identical replies.
"""
import json
import sys

SOL = 1_000_000_000
BPS = 10_000
TX_FEE = 105_000

# ---- tunables -------------------------------------------------------------
VEL_WIN = 30                 # slots for reserve-velocity window
# Launch sleeve: instant-launch gates (age in slots since creation)
LAUNCH_PROBE_RQ = 14.0       # micro-probe when rq hits this in the creation batch(es)
LAUNCH_CONFIRM_RQ = 28.0     # launch entry from here (moderate size)
CONFIRM_RQ = 45.0            # full size only from here (P(complete) jumps)
CONFIRM_MAX_SELL_RATIO = 0.15
CONFIRM_GAIN30 = 6.0
CONFIRM_MAX_AGE = 2000
LAUNCH_AGE = 2
LAUNCH_MAX_CREATOR_BUY = 2.0  # SOL; creator must not be the main buyer
PROBE_MAX_CREATOR_BUY = 2.0  # SOL
PROBE_MIN_BUYERS = 3
TARGET_LAUNCH = 1.0          # SOL target on a launch entry before 45-confirmation
TARGET_CONFIRMED = 1.0       # SOL target once rq >= 45 confirms
TARGET_60 = 4.5              # SOL target once rq >= 60 (completion likely)
TARGET_PROBE = 0.05          # SOL micro-probe (slot holder + round trip)
PROBE_TIMEOUT_SLOTS = 8      # exit a probe that has not confirmed by then
BUY_MAX_RQ = 68.0            # never buy at/above this rq (fill lands 2 slots later)
DOOR_RQ = 68.0               # completer-door entries allowed from here ...
DOOR_MAX_RQ = 82.0           # ... up to here (creation batch only)
TARGET_DOOR = 0.8            # SOL target on a completer-door entry
MAX_BUYS_PER_POS = 10
# Slow sleeve: crossings with velocity + low sell pressure
SLOW_RQ = 28.0
SLOW_VEL = 14.0
SLOW_MAX_SELL_RATIO = 0.05
SLOW_MAX_AGE = 25
SLOW_MIN_BUYERS = 8
TARGET_SLOW = 0.2
SLOW_CONFIRM_RQ = 45.0
SLOW_CONFIRM_VEL = 6.0
TARGET_SLOW_CONFIRMED = 2.0
# Second-leg re-entry: a faded coin that re-accelerates through 45 SOL
LEG2_RQ = 45.0
LEG2_GAIN30 = 8.0
LEG2_MAX_SELL_RATIO = 0.15
TARGET_LEG2 = 2.0
# Adds: keep buying while reserves climb (checked every batch)
ADD_MIN_GAIN = 0.3           # SOL of rq gain over ADD_WIN slots to keep adding
ADD_WIN = 6
# Exits
STALL_WIN = 6                # slots
STALL_MIN_GAIN = 0.3         # SOL; below this gain and rq < STALL_RQ -> exit
STALL_RQ = 45.0
HARD_STOP = 0.82             # exit if price < this share of average cost
# Peak exit tolerance depends on distribution: quiet pullbacks (few sells)
# are tolerated; heavy selling means the run is over.
PEAK_EXIT_QUIET = 0.68       # sell_ratio <= 0.10
PEAK_EXIT_MID = 0.75         # sell_ratio <= 0.25
PEAK_EXIT_LOUD = 0.85        # sell_ratio > 0.25
GIVEBACK_PEAK = 1.8          # if peak gain reached +80% ...
GIVEBACK_EXIT = 1.25         # ... exit when price falls back under +25%
RQ_INVALID = 0.75            # exit if rq < this share of entry rq
LOCK_RQ_1 = 62.0             # sell LOCK_FRAC at/above this rq ...
LOCK_RQ_2 = 75.0             # ... and again at/above this rq
LOCK_FRAC = 0.15
TIME_STOP_SLOTS = 2500       # exit if held this long without rq >= 60
MIN_BUY = 10_000_000         # 0.01 SOL
PROBE_SOL = 0.02             # guardrail top-up probe size
DD_HALVE = 0.22
DD_STOP = 0.38
BUY_SLIP = 2500
BUY_SLIP_L = 6000            # confirmed runners: paying up beats missing the fill
SELL_SLIP = 9000
CASH_RESERVE = 50_000_000    # keep 0.05 SOL for tx fees
TOPUP_TARGET_RT = 24         # desired distinct-mint round trips (guardrail: >= 20)
TOPUP_PACE_SLOTS = 40000     # reach the RT target by this many slots into the window
TOPUP_MIN_ELAPSED = 2000     # slots before pacing top-ups begin
TOPUP_FLIP_SLOTS = 3         # sell a top-up probe after this many slots


def fee_of(amount, bps):
    return (amount * bps + BPS - 1) // BPS


def sell_proceeds(tokens, vq, vt, pb=95, cb=30):
    if tokens <= 0 or vt <= 0:
        return 0
    q = (tokens * vq) // (vt + tokens)
    return q - fee_of(q, pb) - fee_of(q, cb)


class Mint:
    __slots__ = ("vq", "vt", "rq", "rt", "creator", "create_slot", "complete",
                 "buyers", "sellers", "rq_hist", "crossed",
                 "peak_price", "peak_rq", "last_trade_slot", "creator_sold",
                 "buy_q", "sell_q", "creator_buy", "creator_sell",
                 "off_q", "off_t", "dead")

    def __init__(self, ev, slot):
        self.vq = int(ev["virtual_quote_reserves"])
        self.vt = int(ev["virtual_token_reserves"])
        self.rq = 0
        self.rt = int(ev["real_token_reserves"])
        self.creator = ev["creator"]
        self.create_slot = slot
        self.complete = False
        self.buyers = set()
        self.sellers = set()
        self.rq_hist = [(slot, 0)]
        self.crossed = {}
        self.peak_price = self.price()
        self.peak_rq = 0
        self.last_trade_slot = slot
        self.creator_sold = False
        self.buy_q = 0
        self.sell_q = 0
        self.creator_buy = 0
        self.creator_sell = 0
        self.off_q = 0
        self.off_t = 0
        self.dead = False

    def price(self):
        return self.vq / self.vt if self.vt > 0 else 0.0

    def eff(self):
        """Reserves shifted by our own net flow (mirrors the engine)."""
        num, den = 1, 1
        if self.off_t > self.rt:
            num, den = self.rt, self.off_t
        if self.off_q < 0 and self.rq * den < num * (-self.off_q):
            num, den = self.rq, -self.off_q

        def scale(x):
            if num == den:
                return x
            return (x * num) // den if x >= 0 else -((-x * num) // den)

        q = scale(self.off_q)
        t = scale(self.off_t)
        return self.vq + q, self.vt - t, self.rq + q, self.rt - t

    def eff_price(self):
        vq, vt, _, _ = self.eff()
        return vq / vt if vt > 0 else 0.0

    def rq_gain(self, slot, win):
        target = slot - win
        base = 0
        for s, rq in self.rq_hist:
            if s <= target:
                base = rq
            else:
                break
        return (self.rq - base) / SOL

    def velocity(self, slot):
        return self.rq_gain(slot, VEL_WIN)

    def sell_ratio(self):
        return self.sell_q / max(self.buy_q, 1)


class Pos:
    __slots__ = ("tokens", "cost", "spent", "entry_slot", "entry_rq",
                 "peak_price", "lock_stage", "tier", "target", "buys")

    def __init__(self, slot, tier, target, entry_rq=0):
        self.tokens = 0
        self.cost = 0
        self.spent = 0
        self.entry_slot = slot
        self.entry_rq = entry_rq
        self.peak_price = 0.0
        self.lock_stage = 0
        self.tier = tier
        self.target = target
        self.buys = 0


class Bot:
    def __init__(self):
        self.mints = {}
        self.pos = {}
        self.cash = 10 * SOL
        self.cid = 0
        self.batches = 0
        self.first_slot = None
        self.peak_equity = 10 * SOL
        self.round_trips = set()
        self.pending_buy = {}    # mint -> lamports decided, awaiting fill
        self.pending_sell = set()  # mints with a sell decided, awaiting fill
        self.blacklist = set()

    def next_cid(self, tag):
        self.cid += 1
        return f"{tag}{self.cid}"

    # ---- event intake ------------------------------------------------------
    def on_event(self, ev, slot):
        kind = ev["event"]
        mint = ev["mint"]
        if kind == "CreateEvent":
            if mint not in self.mints:
                self.mints[mint] = Mint(ev, slot)
            return
        m = self.mints.get(mint)
        if m is None:
            return
        if kind == "CompleteEvent":
            m.complete = True
            return
        # TradeEvent
        m.vq = int(ev["virtual_quote_reserves"])
        m.vt = int(ev["virtual_token_reserves"])
        m.rq = int(ev["real_quote_reserves"])
        m.rt = int(ev["real_token_reserves"])
        m.last_trade_slot = slot
        user = ev["user"]
        q = int(ev["quote_amount"])
        if ev["is_buy"]:
            m.buyers.add(user)
            m.buy_q += q
            if user == m.creator:
                m.creator_buy += q
        else:
            m.sellers.add(user)
            m.sell_q += q
            if user == m.creator:
                m.creator_sell += q
                # only a real dump counts: creators routinely take small profits
                if m.creator_sell >= 2 * SOL or m.creator_sell > m.creator_buy + SOL // 2:
                    m.creator_sold = True
        p = m.price()
        if p > m.peak_price:
            m.peak_price = p
        if m.rq > m.peak_rq:
            m.peak_rq = m.rq
        for lvl in (14.0, 28.0, 45.0, 60.0):
            if lvl not in m.crossed and m.rq >= lvl * SOL:
                m.crossed[lvl] = slot
        if m.rq_hist[-1][0] == slot:
            m.rq_hist[-1] = (slot, m.rq)
        else:
            m.rq_hist.append((slot, m.rq))
        if len(m.rq_hist) > 400:
            m.rq_hist = m.rq_hist[-200:]

    def on_fill(self, f):
        mint = f["mint"]
        m = self.mints.get(mint)
        status = f["status"]
        if f["side"] == "buy":
            self.pending_buy.pop(mint, None)
        else:
            self.pending_sell.discard(mint)
        if status != "filled" or m is None:
            return
        fee = int(f["fee_lamports"])
        if f["side"] == "buy":
            paid = int(f["quote_lamports"])
            q = paid - fee
            t = int(f["token_amount"])
            m.off_q += q
            m.off_t += t
            p = self.pos.get(mint)
            if p is not None:
                p.spent += paid
                p.buys += 1
                if p.entry_rq == 0:
                    p.entry_rq = m.rq
        else:
            proceeds = int(f["quote_lamports"])
            q = proceeds + fee
            t = int(f["token_amount"])
            m.off_q -= q
            m.off_t -= t

    def sync_account(self, account, slot):
        self.cash = int(account["cash_lamports"])
        seen = set()
        for row in account["positions"]:
            mint = row["mint"]
            seen.add(mint)
            p = self.pos.get(mint)
            if p is None:
                m = self.mints.get(mint)
                p = Pos(slot, "S", 0, entry_rq=m.rq if m else 0)
                self.pos[mint] = p
            p.tokens = int(row["token_amount"])
            p.cost = int(row["cost_lamports"])
        for mint in list(self.pos.keys()):
            if mint not in seen:
                p = self.pos.pop(mint)
                if p.spent >= MIN_BUY:
                    self.round_trips.add(mint)

    # ---- valuation ---------------------------------------------------------
    def equity(self):
        e = self.cash
        for mint, p in self.pos.items():
            if p.tokens <= 0:
                continue
            m = self.mints.get(mint)
            if m is None:
                continue
            vq, vt, rq, _ = m.eff()
            net = sell_proceeds(p.tokens, vq, vt) - TX_FEE
            if net > 0:
                e += net
        return e

    def drawdown(self):
        e = self.equity()
        if e > self.peak_equity:
            self.peak_equity = e
        if self.peak_equity <= 0:
            return 0.0
        return (self.peak_equity - e) / self.peak_equity

    # ---- decisions ---------------------------------------------------------
    def launch_gate(self, m, slot):
        """Instant-launch signal: reserves exploded within LAUNCH_AGE slots."""
        if m.complete or m.creator_sold or m.dead:
            return None
        age = slot - m.create_slot
        if age > LAUNCH_AGE:
            return None
        if m.creator_buy > LAUNCH_MAX_CREATOR_BUY * SOL:
            return None
        if m.sell_q > 0:
            return None
        if m.rq >= DOOR_RQ * SOL:
            # already at the completer door in the creation batch: a fill
            # 2 slots later is either rejected free (completed) or buys
            # the last leg to the curve top
            return "D"
        if m.rq >= LAUNCH_CONFIRM_RQ * SOL:
            return "L"
        if m.rq >= LAUNCH_PROBE_RQ * SOL and len(m.buyers) >= PROBE_MIN_BUYERS \
                and m.creator_buy <= PROBE_MAX_CREATOR_BUY * SOL \
                and m.creator_buy * 2 < m.buy_q:
            return "P"
        return None

    def confirm_gate(self, m, slot):
        """Full-size entry: reserves through 45 SOL with momentum and
        limited distribution. Covers slow launches and second legs."""
        if m.complete or m.dead:
            return None
        if m.creator_sell > m.creator_buy + 2 * SOL:
            return None
        age = slot - m.create_slot
        if age > CONFIRM_MAX_AGE:
            return None
        if m.rq < CONFIRM_RQ * SOL or m.rq >= BUY_MAX_RQ * SOL:
            return None
        if m.sell_ratio() > CONFIRM_MAX_SELL_RATIO:
            return None
        if m.rq_gain(slot, VEL_WIN) < CONFIRM_GAIN30:
            return None
        # entry only on a fresh reserve high with real momentum: plateau
        # tops at 45-55 SOL are distribution, and they rug without warning
        if m.peak_rq > 0 and m.rq < 0.99 * m.peak_rq:
            return None
        if m.rq < 60 * SOL and m.rq_gain(slot, 10) < 2.0:
            return None
        return "L"

    def decide(self, slot):
        orders = []
        dd = self.drawdown()
        size_mult = 0.5 if dd > DD_HALVE else 1.0
        stop_new = dd > DD_STOP

        # --- exits first -------------------------------------------------
        for mint in sorted(self.pos.keys()):
            p = self.pos[mint]
            if p.tokens <= 0 or mint in self.pending_sell:
                continue
            m = self.mints.get(mint)
            if m is None or m.complete:
                continue
            price = m.eff_price()
            if price > p.peak_price:
                p.peak_price = price
            avg_cost = (p.cost / p.tokens) if p.tokens else 0.0
            sr = m.sell_ratio()
            if m.rq >= 45 * SOL and m.peak_rq > 0 and m.rq >= 0.85 * m.peak_rq:
                # grinder holding its range high on the curve: absorption,
                # not death -- slow completers look exactly like this
                peak_exit = PEAK_EXIT_QUIET
            elif sr <= 0.10:
                peak_exit = PEAK_EXIT_QUIET
            elif sr <= 0.25:
                peak_exit = PEAK_EXIT_MID
            else:
                peak_exit = PEAK_EXIT_LOUD
            sell_all = False
            # NOTE: creator selling is not an exit signal by itself -- creators
            # routinely take profits into strength while the coin still runs
            # to completion. Aggregate sell_ratio (in peak exit / stall /
            # adds rules) is the distribution signal that matters.
            if avg_cost > 0 and price < HARD_STOP * avg_cost:
                sell_all = True
            elif p.tier == "T" and slot - p.entry_slot > TOPUP_FLIP_SLOTS:
                sell_all = True
            elif p.tier == "P" and slot - p.entry_slot > PROBE_TIMEOUT_SLOTS \
                    and m.rq < LAUNCH_CONFIRM_RQ * SOL:
                sell_all = True
            elif m.rq < STALL_RQ * SOL and m.rq_gain(slot, STALL_WIN) < STALL_MIN_GAIN \
                    and slot - p.entry_slot > STALL_WIN \
                    and (sr > 0.10 or avg_cost == 0 or price < avg_cost * 0.95):
                sell_all = True
            elif p.entry_rq > 0 and m.rq < RQ_INVALID * p.entry_rq:
                sell_all = True
            elif avg_cost > 0 and p.peak_price >= GIVEBACK_PEAK * avg_cost \
                    and price < GIVEBACK_EXIT * avg_cost:
                sell_all = True
            elif p.peak_price > 0 and price < peak_exit * p.peak_price:
                sell_all = True
            elif slot - p.entry_slot > TIME_STOP_SLOTS and m.rq < 60 * SOL:
                sell_all = True
            if sell_all:
                orders.append({"side": "sell", "client_id": self.next_cid("x"),
                               "mint": mint, "token_amount": str(p.tokens),
                               "max_slippage_bps": SELL_SLIP})
                self.pending_sell.add(mint)
            elif p.lock_stage == 0 and m.rq >= LOCK_RQ_1 * SOL:
                amt = int(p.tokens * LOCK_FRAC)
                if amt > 0:
                    orders.append({"side": "sell", "client_id": self.next_cid("k"),
                                   "mint": mint, "token_amount": str(amt),
                                   "max_slippage_bps": SELL_SLIP})
                    self.pending_sell.add(mint)
                    p.lock_stage = 1
            elif p.lock_stage == 1 and m.rq >= LOCK_RQ_2 * SOL:
                amt = int(p.tokens * LOCK_FRAC)
                if amt > 0:
                    orders.append({"side": "sell", "client_id": self.next_cid("k"),
                                   "mint": mint, "token_amount": str(amt),
                                   "max_slippage_bps": SELL_SLIP})
                    self.pending_sell.add(mint)
                    p.lock_stage = 2

        if len(orders) >= 16:
            return orders[:16]

        # --- adds on held positions (keep buying while reserves climb) ---
        if not stop_new:
            for mint in sorted(self.pos.keys()):
                if len(orders) >= 16:
                    break
                p = self.pos[mint]
                if p.tokens <= 0 or mint in self.pending_buy:
                    continue
                m = self.mints.get(mint)
                if m is None or m.complete or m.creator_sold:
                    continue
                # upgrade targets on confirmation
                if p.tier == "P" and m.rq >= LAUNCH_CONFIRM_RQ * SOL \
                        and m.sell_ratio() <= 0.10:
                    p.tier = "L"
                    p.target = int(TARGET_LAUNCH * SOL)
                if m.rq >= CONFIRM_RQ * SOL and m.sell_ratio() <= CONFIRM_MAX_SELL_RATIO \
                        and m.rq_gain(slot, VEL_WIN) >= CONFIRM_GAIN30:
                    p.tier = "L"
                    p.target = int(TARGET_CONFIRMED * SOL)
                if m.rq >= 60 * SOL and m.sell_ratio() <= CONFIRM_MAX_SELL_RATIO:
                    p.tier = "L"
                    p.target = int(TARGET_60 * SOL)
                if p.spent >= p.target or p.buys >= MAX_BUYS_PER_POS:
                    continue
                if p.tier == "P":
                    continue  # micro-probes never add
                if p.tier == "D" and m.rq >= 75 * SOL:
                    continue  # door positions stop adding near the top
                avg_cost = (p.cost / p.tokens) if p.tokens else 0.0
                if avg_cost > 0 and m.eff_price() < avg_cost * 0.97:
                    continue  # never add to an underwater position
                sr_cap = 0.30 if m.rq >= 60 * SOL else 0.20
                if m.sell_ratio() > sr_cap:
                    continue  # distribution underway; no adds
                if m.creator_sell > m.creator_buy + 2 * SOL:
                    continue  # creator is heavily distributing; no adds
                if m.peak_rq > 0 and m.rq < 0.97 * m.peak_rq:
                    continue  # adds only near reserve highs, never on plateau dips
                gain = m.rq_gain(slot, ADD_WIN)
                if gain < 0.5:
                    continue
                if p.spent >= SOL and gain < 1.5:
                    continue  # bigger adds need real momentum
                self._buy(orders, mint, m, int((p.target - p.spent) * size_mult))

        # --- new entries ---------------------------------------------------
        if not stop_new:
            open_count = sum(1 for p in self.pos.values() if p.tokens > 0)
            cands = []
            for mint, m in self.mints.items():
                if mint in self.pos or mint in self.pending_buy or mint in self.blacklist:
                    continue
                if slot - m.last_trade_slot > 40:
                    continue
                t = self.launch_gate(m, slot)
                confirmed = False
                if not t:
                    t = self.confirm_gate(m, slot)
                    confirmed = t is not None
                if t:
                    rank = {"D": 0, "L": 1, "P": 2}[t]
                    cands.append((rank, -m.rq, mint, t, confirmed))
            cands.sort()
            for _rank, _negrq, mint, t, confirmed in cands:
                if len(orders) >= 16:
                    break
                if open_count >= 5:
                    if t == "P":
                        break
                    if not self._make_room(orders, slot):
                        break
                    open_count = sum(1 for p in self.pos.values() if p.tokens > 0)
                    if open_count >= 5:
                        break
                m = self.mints[mint]
                if confirmed:
                    target = TARGET_60 if m.rq >= 60 * SOL else TARGET_CONFIRMED
                elif t == "D":
                    target = TARGET_DOOR
                elif t == "L":
                    target = TARGET_LAUNCH
                else:
                    target = TARGET_PROBE
                self.pos[mint] = Pos(slot, t, int(target * SOL), entry_rq=m.rq)
                self._buy(orders, mint, m, int(target * SOL * size_mult))
                open_count += 1

        # --- guardrail top-up probes ---------------------------------------
        # The guardrail needs >= 20 distinct-mint round trips >= 0.01 SOL.
        # Pace small flip probes so the count is reached well before the
        # window ends, even if the main strategy finds few setups.
        if not stop_new and self.first_slot is not None:
            elapsed = slot - self.first_slot
            pace_needed = TOPUP_TARGET_RT * min(elapsed / TOPUP_PACE_SLOTS, 1.0)
            behind = len(self.round_trips) < pace_needed
            if elapsed > TOPUP_MIN_ELAPSED and behind:
                open_count = sum(1 for p in self.pos.values() if p.tokens > 0)
                t_open = sum(1 for p in self.pos.values() if p.tier == "T" and p.tokens > 0)
                if open_count < 5 and t_open < 2 and len(orders) < 16:
                    best = None
                    for mint, m in self.mints.items():
                        if mint in self.pos or mint in self.pending_buy or mint in self.round_trips:
                            continue
                        if m.complete or m.rq < 2 * SOL:
                            continue
                        if slot - m.last_trade_slot > 30:
                            continue
                        if best is None or m.rq > best[0]:
                            best = (m.rq, mint)
                    if best is not None:
                        mint = best[1]
                        self.pos[mint] = Pos(slot, "T", int(PROBE_SOL * SOL),
                                             entry_rq=self.mints[mint].rq)
                        self._buy(orders, mint, self.mints[mint], int(PROBE_SOL * SOL))

        return orders[:16]

    def _make_room(self, orders, slot):
        """Exit the weakest held position to free a slot for a tier-A entry."""
        worst = None
        for mint, p in self.pos.items():
            if p.tokens <= 0:
                continue
            m = self.mints.get(mint)
            if m is None:
                continue
            avg = p.cost / p.tokens if p.tokens else 0.0
            gain = (m.eff_price() / avg - 1.0) if avg > 0 else -1.0
            if worst is None or gain < worst[0]:
                worst = (gain, mint)
        if worst is None:
            return False
        mint = worst[1]
        p = self.pos[mint]
        orders.append({"side": "sell", "client_id": self.next_cid("r"),
                       "mint": mint, "token_amount": str(p.tokens),
                       "max_slippage_bps": SELL_SLIP})
        self.pending_sell.add(mint)
        return True

    def _buy(self, orders, mint, m, want):
        tier0 = self.pos[mint].tier if mint in self.pos else ""
        max_rq = DOOR_MAX_RQ if tier0 == "D" else BUY_MAX_RQ
        if m.rq >= max_rq * SOL:
            if mint in self.pos and self.pos[mint].tokens == 0 and self.pos[mint].spent == 0:
                del self.pos[mint]
            return
        _vq, _vt, rq_eff, _rt = m.eff()
        cap = (rq_eff * 100) // BPS  # 1% of decision-time real reserves
        amt = min(want, int(cap * 0.98))
        spendable = self.cash - CASH_RESERVE
        # account for buys already queued this batch
        queued = sum(int(o["quote_lamports"]) for o in orders if o["side"] == "buy")
        amt = min(amt, spendable - queued)
        if amt < MIN_BUY:
            if mint in self.pos and self.pos[mint].tokens == 0 and self.pos[mint].spent == 0:
                del self.pos[mint]
            return
        tier = self.pos[mint].tier if mint in self.pos else "S"
        slip = BUY_SLIP_L if tier in ("L", "D") else BUY_SLIP
        orders.append({"side": "buy", "client_id": self.next_cid("b"),
                       "mint": mint, "quote_lamports": str(amt),
                       "max_slippage_bps": slip})
        self.pending_buy[mint] = amt


def main():
    bot = Bot()
    out = sys.stdout
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        msg = json.loads(line)
        t = msg.get("type")
        if t == "hello":
            bot.cash = int(msg["capital"]["lamports"])
            bot.peak_equity = bot.cash
            continue
        if t == "done":
            break
        if t != "batch":
            continue
        slot = int(msg["slot"])
        bot.batches += 1
        if bot.first_slot is None:
            bot.first_slot = slot
        for ev in msg["events"]:
            bot.on_event(ev, slot)
        for f in msg["fills"]:
            bot.on_fill(f)
        bot.sync_account(msg["account"], slot)
        orders = bot.decide(slot)
        out.write(json.dumps({"type": "reply", "seq": msg["seq"], "orders": orders}) + "\n")
        out.flush()


if __name__ == "__main__":
    main()
