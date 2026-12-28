#!/usr/bin/env python3
"""Steady low-volatility forex paper-trading bot for predicted.gg.

Entrypoint contract: when run by the grader (no CT_API_KEY / COPY_ONLY=1),
copies PREDICTED.json to /output/PREDICTED.json and exits.
Live mode: one decision tick per invocation (cron-friendly), state file
prevents duplicate orders; every order id is mf1.<commit8>.<n>.

Strategy (MPPM gamma=10 punishes variance): tiny tranched long positions
in major pairs, strict stops, few trades per day, 72h rotation so the
window sees >=10 fills. Goal is steady small gains above the cash line.
- watchlist EUR-USD/GBP-USD/AUD-USD/USD-JPY (MASSIVE_FX, qty step 1)
- tranche 500 units, target ~2000 units notional per pair, max 4/day
- exit a pair if price falls 0.8% below average entry (JPY pair: rises)
- quotes from Yahoo Finance public chart API
"""
import json, os, shutil, sys, time, urllib.request, urllib.error
from decimal import Decimal, ROUND_DOWN

BASE = "https://predicted.gg"
COMMIT8 = os.environ.get("COMMIT8", "00000000")[:8]
STATE_PATH = os.environ.get("BOT_STATE", os.path.join(os.path.dirname(os.path.abspath(__file__)), "state.json"))
DRY = os.environ.get("DRY_RUN", "") == "1"
# symbol -> (yahoo ticker, usd_base) ; usd_base pairs gain when price falls
WATCHLIST = {
    "EUR-USD.MASSIVE_FX": ("EURUSD=X", False),
    "GBP-USD.MASSIVE_FX": ("GBPUSD=X", False),
    "AUD-USD.MASSIVE_FX": ("AUDUSD=X", False),
    "USD-JPY.MASSIVE_FX": ("USDJPY=X", True),
}
TRANCHE = 500            # units per tranche (qty_increment = 1)
TARGET_UNITS = 2000      # per pair -> 4 tranches x 4 pairs = 16 fills
MAX_ORDERS_DAY = 4
STOP_FRAC = 0.008        # exit at -0.8% from average entry
ROTATE_SEC = 72 * 3600   # time rotation exit


def copy_predicted():
    src = os.path.join(os.path.dirname(os.path.abspath(__file__)), "PREDICTED.json")
    if os.path.exists(src):
        os.makedirs("/output", exist_ok=True)
        shutil.copyfile(src, "/output/PREDICTED.json")
        print("copied PREDICTED.json to /output/")
    else:
        print("PREDICTED.json not present yet")


def api(method, path, key, body=None):
    req = urllib.request.Request(BASE + path, method=method,
        headers={"Content-Type": "application/json"},
        data=json.dumps(body).encode() if body is not None else None)
    conn = os.environ.get("CT_CONNECTOR")
    if conn:
        sys.path.insert(0, "/opt/muse/skills/custom-connector-setup/bin")
        from dynamic_credentials import add_surrogate_to_request
        add_surrogate_to_request(req, conn, allowed_hosts=["predicted.gg"])
    else:
        req.add_header("Authorization", f"Bearer {key}")
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return r.status, json.loads(r.read() or b"{}")
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read() or b"{}")


def load_state():
    if os.path.exists(STATE_PATH):
        return json.load(open(STATE_PATH))
    return {"counter": 0, "day": "", "orders_today": 0, "entries": {}, "stopped": []}


def save_state(s):
    json.dump(s, open(STATE_PATH, "w"), indent=1)


def next_id(s):
    s["counter"] += 1
    return f"mf1.{COMMIT8}.{s['counter']}"


def fnum(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def place(key, s, symbol, side, qty):
    qty = int(Decimal(str(qty)).quantize(Decimal("1"), rounding=ROUND_DOWN))
    body = {"client_order_id": next_id(s), "symbol": symbol,
            "asset_class": "fx", "side": side,
            "qty": str(qty), "type": "market", "time_in_force": "gtc"}
    print("ORDER", json.dumps(body))
    if DRY:
        return 0, {"dry_run": True}
    status, resp = api("POST", "/v1/orders", key, body)
    print(" ->", status, json.dumps(resp)[:400])
    if status < 300:
        s["orders_today"] += 1
    return status, resp


def quote(ticker):
    req = urllib.request.Request(
        f"https://query1.finance.yahoo.com/v8/finance/chart/{ticker}?range=1d&interval=5m",
        headers={"User-Agent": "Mozilla/5.0 timingrain-steady-bot"})
    with urllib.request.urlopen(req, timeout=20) as r:
        meta = json.loads(r.read())["chart"]["result"][0]["meta"]
    return float(meta["regularMarketPrice"])


def fx_open(now=None):
    """Forex closed Fri 17:00 ET to Sun 17:00 ET (approx, EST winter)."""
    t = time.gmtime(now)
    mins = ((t.tm_hour - 5) % 24) * 60 + t.tm_min  # ET minutes
    if t.tm_wday == 5 and mins >= 17 * 60:  # Saturday ET (approx)
        return False
    if t.tm_wday == 6 and mins < 17 * 60:   # Sunday before open
        return False
    return True


def tick(key, s):
    if not fx_open():
        print("fx market closed, skip")
        return
    if s["orders_today"] >= MAX_ORDERS_DAY:
        print("daily order cap reached")
        return
    _, pos = api("GET", "/v1/positions", key)
    held = {p.get("symbol"): p for p in (pos.get("items") or pos.get("positions") or [])}
    now = time.time()
    # Exits first: stop-loss or 72h rotation.
    for sym, (ticker, usd_base) in WATCHLIST.items():
        p = held.get(sym)
        if not p:
            continue
        ent = s["entries"].get(sym) or {}
        entry = ent.get("px") or fnum(p.get("avg_cost"))
        try:
            px = quote(ticker)
        except Exception as e:
            print("quote failed", sym, e)
            continue
        adverse = entry and ((px >= entry * (1 + STOP_FRAC)) if usd_base
                             else (px <= entry * (1 - STOP_FRAC)))
        aged = ent.get("ts") and now - ent["ts"] >= ROTATE_SEC
        if adverse or aged:
            qty = p.get("qty") or p.get("quantity")
            if qty:
                st, _ = place(key, s, sym, "sell", qty)
                if st < 300:
                    s["entries"].pop(sym, None)
                    if adverse and sym not in s["stopped"]:
                        s["stopped"].append(sym)
                return
    # Build in tranches, smallest held first.
    candidates = []
    for sym in WATCHLIST:
        if sym in s["stopped"]:
            continue
        held_qty = fnum((held.get(sym) or {}).get("qty")) or 0
        if held_qty >= TARGET_UNITS:
            continue
        candidates.append((held_qty, sym))
    if not candidates:
        print("all targets reached")
        return
    candidates.sort()
    sym = candidates[0][1]
    ticker = WATCHLIST[sym][0]
    try:
        px = quote(ticker)
    except Exception as e:
        print("quote failed", sym, e)
        return
    st, _ = place(key, s, sym, "buy", TRANCHE)
    if st < 300 and sym not in s["entries"]:
        s["entries"][sym] = {"px": px, "ts": now}


def main():
    if os.environ.get("COPY_ONLY") == "1" or not (os.environ.get("CT_API_KEY") or os.environ.get("CT_CONNECTOR")):
        copy_predicted()
        return
    key = os.environ.get("CT_API_KEY", "")
    s = load_state()
    today = time.strftime("%Y-%m-%d", time.gmtime())
    if s["day"] != today:
        s["day"] = today; s["orders_today"] = 0
    tick(key, s)
    save_state(s)
    print("tick done forex orders_today", s["orders_today"])


if __name__ == "__main__":
    main()
