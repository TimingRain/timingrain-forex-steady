#!/usr/bin/env python3
"""Steady major-pair FX bot for the predicted.gg paper venue.

Design notes (written for the make.fun forex week):
  * The ranking metric punishes variance hard, so every position is built
    in four small tranches instead of one lump, and no pair may exceed
    roughly two thousand dollars of notional.
  * One invocation performs at most one order.  An hourly cron therefore
    spreads entries over time, which both smooths the entry price and
    guarantees the minimum fill count is reached gradually.
  * Exits are mechanical: a -0.8% stop, a +1.2% take-profit, or a
    72-hour time rotation, whichever arrives first.
  * Every order id carries the mf1.<commit8>.<n> tag the race requires.

Authentication, in priority order:
  1. CT_API_KEY in the environment  -> direct HTTPS calls.
  2. CT_CONNECTOR naming a Muse custom connector -> the local helper
     script injects the vault credential; the key never touches disk.
  3. Neither -> grader mode: copy PREDICTED.json to /output and exit.
"""

from __future__ import annotations

import json
import math
import os
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

VENUE = "https://predicted.gg"
HERE = Path(__file__).resolve().parent

# --------------------------------------------------------------------------
# Strategy constants
# --------------------------------------------------------------------------

TRANCHE_USD = 500.0          # notional added per tick, per pair
TRANCHES_PER_PAIR = 4        # 4 x $500 = ~$2,000 ceiling per pair
STOP_PCT = -0.008            # cut a pair that falls 0.8% under cost
TAKE_PCT = 0.012             # bank a pair that rises 1.2% over cost
ROTATE_AFTER_S = 72 * 3600   # time exit keeps fills coming
DAILY_ORDER_CAP = 4          # hard ceiling on orders per UTC day
MAX_PAIR_NOTIONAL = 2200.0   # never let one pair grow past ~$2.2k
MAX_ORDER_FRAC = 0.20        # venue refuses >25% of equity; stay under 20%
FAIL_COOLDOWN_S = 6 * 3600   # a refused symbol sits out instead of retrying


@dataclass(frozen=True)
class Pair:
    """One tradable major and where to read its public quote."""

    venue_symbol: str        # symbol understood by predicted.gg
    yahoo_symbol: str        # symbol understood by Yahoo Finance
    usd_per_unit: float      # rough USD value of one unit (sizing only)


# Venue quantities are denominated in the pair's BASE currency, so
# usd_per_unit is the USD value of one base unit: ~1.07 for EUR-USD
# (qty in EUR), but exactly 1.0 for USD-JPY (qty in USD, price quoted
# in JPY per USD).  Using the JPY unit value (~0.0064) here once sized
# a USD-JPY tranche at 78,125 units = $78k notional, which the venue
# refused under its 25%-of-equity size cap.
PAIRS = (
    Pair("EUR-USD.MASSIVE_FX", "EURUSD=X", 1.07),
    Pair("GBP-USD.MASSIVE_FX", "GBPUSD=X", 1.27),
    Pair("AUD-USD.MASSIVE_FX", "AUDUSD=X", 0.65),
    Pair("USD-JPY.MASSIVE_FX", "JPY=X", 1.0),
)
PAIR_BY_SYMBOL = {p.venue_symbol: p for p in PAIRS}


def tranche_qty(pair: Pair) -> int:
    """Units that make one tranche worth about TRANCHE_USD.

    The MASSIVE_FX instruments trade in whole units, so a plain round
    is the correct quantisation for every pair in the universe.
    """
    return max(1, round(TRANCHE_USD / pair.usd_per_unit))


def capped_qty(pair: Pair, equity: float | None) -> int:
    """Tranche size, hard-capped at MAX_ORDER_FRAC of equity notional.

    Belt and braces behind the sizing constants: whatever a pair's
    unit value is believed to be, one order may never approach the
    venue's 25%-of-equity refusal line.
    """
    qty = tranche_qty(pair)
    if equity and equity > 0:
        cap = math.floor(MAX_ORDER_FRAC * equity / pair.usd_per_unit)
        qty = min(qty, cap)
    return max(0, qty)


# --------------------------------------------------------------------------
# Venue transport
# --------------------------------------------------------------------------

class VenueError(RuntimeError):
    pass


class Venue:
    """Thin JSON client with the two credential routes described above."""

    def __init__(self) -> None:
        self.api_key = os.environ.get("CT_API_KEY", "").strip()
        self.connector = os.environ.get("CT_CONNECTOR", "").strip()

    @property
    def live(self) -> bool:
        return bool(self.api_key or self.connector)

    def call(self, method: str, path: str, payload: dict | None = None):
        if self.api_key:
            return self._direct(method, path, payload)
        return self._via_helper(method, path, payload)

    def _direct(self, method: str, path: str, payload: dict | None):
        body = json.dumps(payload).encode() if payload is not None else None
        req = urllib.request.Request(VENUE + path, data=body, method=method)
        req.add_header("Authorization", f"Bearer {self.api_key}")
        req.add_header("Content-Type", "application/json")
        try:
            with urllib.request.urlopen(req, timeout=45) as resp:
                return json.loads(resp.read().decode())
        except urllib.error.HTTPError as exc:
            raise VenueError(f"{method} {path} -> HTTP {exc.code}") from exc

    def _via_helper(self, method: str, path: str, payload: dict | None):
        helper = (
            Path.home()
            / "workspace" / "custom-connectors" / self.connector
            / "bin" / "predicted.py"
        )
        argv = [sys.executable, str(helper), self.connector, method, path]
        if payload is not None:
            argv.append(json.dumps(payload))
        proc = subprocess.run(argv, capture_output=True, text=True, timeout=90)
        out = proc.stdout.strip()
        if proc.returncode != 0 or out.startswith("HTTP "):
            raise VenueError(f"{method} {path} -> {out[:300]}")
        return json.loads(out)


# --------------------------------------------------------------------------
# Public quotes (the venue itself sends no market data)
# --------------------------------------------------------------------------

def yahoo_quote(symbol: str) -> float | None:
    """Latest regular-market price from Yahoo's public chart endpoint."""
    query = urllib.parse.urlencode({"interval": "5m", "range": "1d"})
    url = f"https://query1.finance.yahoo.com/v8/finance/chart/{symbol}?{query}"
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            doc = json.loads(resp.read().decode())
        meta = doc["chart"]["result"][0]["meta"]
        price = float(meta["regularMarketPrice"])
        return price if price > 0 else None
    except Exception:
        return None


# --------------------------------------------------------------------------
# Persistent state (survives between cron ticks)
# --------------------------------------------------------------------------

class State:
    """JSON ledger: order counter, daily budget, entry marks, cooldowns."""

    def __init__(self, path: Path) -> None:
        self.path = path
        raw = {}
        if path.exists():
            try:
                raw = json.loads(path.read_text())
            except json.JSONDecodeError:
                raw = {}
        self.counter: int = int(raw.get("counter", 0))
        self.day: str = raw.get("day", "")
        self.orders_today: int = int(raw.get("orders_today", 0))
        self.entries: dict = raw.get("entries", {})
        self.stopped: list = raw.get("stopped", [])
        self.cooldowns: dict = raw.get("cooldowns", {})

    def roll_day(self, today: str) -> None:
        """Reset the daily budget and cooldown list on a new UTC day."""
        if self.day != today:
            self.day = today
            self.orders_today = 0
            self.stopped = []

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        blob = {
            "counter": self.counter,
            "day": self.day,
            "orders_today": self.orders_today,
            "entries": self.entries,
            "stopped": self.stopped,
            "cooldowns": self.cooldowns,
        }
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(blob, indent=1))
        tmp.replace(self.path)


# --------------------------------------------------------------------------
# Decision logic
# --------------------------------------------------------------------------

@dataclass
class Holding:
    symbol: str
    qty: float
    avg_cost: float


def fetch_equity(venue: Venue) -> float | None:
    """Account equity in USD, or None if the venue will not say."""
    try:
        doc = venue.call("GET", "/v1/account")
    except VenueError:
        return None
    acct = doc.get("account", doc) if isinstance(doc, dict) else {}
    for key in ("equity", "equity_usd", "balance", "cash", "cash_usd"):
        try:
            value = float(acct.get(key))
        except (TypeError, ValueError):
            continue
        if value > 0:
            return value
    return None


def note_failure(state: State, symbol: str, now: float, exc: Exception) -> str:
    """Persist a refusal and cool the symbol down.

    The order counter has already advanced, so saving here also stops
    the next tick reusing the same client_order_id; the cooldown stops
    it re-placing the identical refused order every hour while other
    pairs could be trading.
    """
    state.cooldowns[symbol] = {"until": now + FAIL_COOLDOWN_S, "err": str(exc)[:200]}
    state.save()
    return f"order refused for {symbol}, cooling down 6h: {exc}"


def fetch_holdings(venue: Venue) -> dict[str, Holding]:
    doc = venue.call("GET", "/v1/positions")
    held: dict[str, Holding] = {}
    for item in doc.get("items", []):
        if item.get("asset_class") != "fx":
            continue
        qty = float(item.get("qty", 0))
        if qty == 0:
            continue
        held[item["symbol"]] = Holding(
            symbol=item["symbol"],
            qty=qty,
            avg_cost=float(item.get("avg_cost", 0) or 0),
        )
    return held


def exit_reason(holding: Holding, state: State, now: float) -> str | None:
    """Why this pair should be closed now, or None to keep holding."""
    pair = PAIR_BY_SYMBOL.get(holding.symbol)
    if pair is None:
        return None
    mark = yahoo_quote(pair.yahoo_symbol)
    if mark and holding.avg_cost > 0:
        drift = mark / holding.avg_cost - 1.0
        if drift <= STOP_PCT:
            return f"stop {drift:+.2%}"
        if drift >= TAKE_PCT:
            return f"take {drift:+.2%}"
    opened = state.entries.get(holding.symbol, {}).get("ts")
    if opened and now - float(opened) >= ROTATE_AFTER_S:
        return "72h rotation"
    return None


def next_entry(held: dict[str, Holding], state: State, now: float) -> Pair | None:
    """Pick the pair furthest below its tranche target.

    Pairs stopped out earlier today sit out until tomorrow so a falling
    knife is not immediately re-bought.  Ties break toward the pair
    listed first, keeping behaviour deterministic.
    """
    best: Pair | None = None
    best_ratio = None
    for pair in PAIRS:
        if pair.venue_symbol in state.stopped:
            continue
        cooling = state.cooldowns.get(pair.venue_symbol, {})
        if float(cooling.get("until", 0) or 0) > now:
            continue
        units = held.get(pair.venue_symbol, Holding(pair.venue_symbol, 0, 0)).qty
        target = tranche_qty(pair) * TRANCHES_PER_PAIR
        if units >= target:
            continue
        # Belt and braces: even if sizing constants change, one pair
        # may not drift beyond the notional ceiling.
        if (units + tranche_qty(pair)) * pair.usd_per_unit > MAX_PAIR_NOTIONAL:
            continue
        ratio = units / target
        if best_ratio is None or ratio < best_ratio:
            best, best_ratio = pair, ratio
    return best


def place(venue: Venue, state: State, symbol: str, side: str, qty: float) -> dict:
    """Submit one tagged market order and advance the ledger."""
    state.counter += 1
    commit8 = os.environ.get("COMMIT8", "localdev")[:8]
    order = {
        "client_order_id": f"mf1.{commit8}.{state.counter}",
        "symbol": symbol,
        "asset_class": "fx",
        "side": side,
        "qty": str(int(qty)) if float(qty).is_integer() else repr(qty),
        "type": "market",
        "time_in_force": "gtc",
    }
    print("ORDER", json.dumps(order), flush=True)
    if os.environ.get("BOT_DRY_RUN"):
        state.orders_today += 1
        print(" -> dry-run, not sent", flush=True)
        return {"order": {"avg_fill_price": None}}
    reply = venue.call("POST", "/v1/orders", order)
    state.orders_today += 1
    print(" ->", json.dumps(reply)[:400], flush=True)
    return reply


def tick(venue: Venue, state: State) -> str:
    """Run one decision cycle; returns a short human-readable summary."""
    now = time.time()
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    state.roll_day(today)
    # Spot FX is shut from Friday evening to Sunday evening UTC; a
    # market order then would only be refused, so sit the tick out.
    moment = datetime.now(timezone.utc)
    if moment.weekday() == 5 or (moment.weekday() == 6 and moment.hour < 22):
        state.save()
        return "weekend, FX market closed"
    if state.orders_today >= DAILY_ORDER_CAP:
        state.save()
        return f"daily cap reached ({state.orders_today}/{DAILY_ORDER_CAP})"

    held = fetch_holdings(venue)

    # Exits outrank entries: protecting the equity curve comes first.
    for symbol, holding in sorted(held.items()):
        reason = exit_reason(holding, state, now)
        if reason is None:
            continue
        try:
            place(venue, state, symbol, "sell", holding.qty)
        except VenueError as exc:
            return note_failure(state, symbol, now, exc)
        state.entries.pop(symbol, None)
        if reason.startswith("stop"):
            state.stopped.append(symbol)
        state.save()
        return f"closed {symbol} ({reason})"

    pair = next_entry(held, state, now)
    if pair is None:
        state.save()
        return "all pairs at target or cooling down"

    qty = capped_qty(pair, fetch_equity(venue))
    if qty <= 0:
        state.save()
        return f"equity cap leaves no room for {pair.venue_symbol}"
    try:
        reply = place(venue, state, pair.venue_symbol, "buy", qty)
    except VenueError as exc:
        return note_failure(state, pair.venue_symbol, now, exc)
    if pair.venue_symbol not in state.entries:
        fill = (reply.get("order") or {}).get("avg_fill_price")
        state.entries[pair.venue_symbol] = {
            "px": float(fill) if fill else yahoo_quote(pair.yahoo_symbol),
            "ts": now,
        }
    state.save()
    return f"bought {qty} {pair.venue_symbol}"


# --------------------------------------------------------------------------
# Entrypoint
# --------------------------------------------------------------------------

def grader_mode() -> int:
    """No credentials: hand the bind file to the grader and stop."""
    source = HERE / "PREDICTED.json"
    target_dir = Path("/output")
    try:
        target_dir.mkdir(parents=True, exist_ok=True)
        if source.exists():
            shutil.copyfile(source, target_dir / "PREDICTED.json")
            print("copied PREDICTED.json to /output")
        else:
            print("PREDICTED.json missing beside main.py")
    except OSError as exc:
        print(f"grader copy skipped: {exc}")
    return 0


def main() -> int:
    venue = Venue()
    if not venue.live:
        return grader_mode()
    state_path = Path(os.environ.get("BOT_STATE", HERE / "state.json"))
    state = State(state_path)
    try:
        summary = tick(venue, state)
    except VenueError as exc:
        # Persist whatever advanced (counter, day roll) so a failed
        # tick never replays identically next hour.
        state.save()
        print(f"tick failed: {exc}", flush=True)
        return 1
    print(f"tick done forex orders_today {state.orders_today} :: {summary}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
