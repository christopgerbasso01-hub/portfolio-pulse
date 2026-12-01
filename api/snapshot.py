"""
Portfolio Pulse — Daily Snapshot Endpoint
=========================================
Called by cron-job.org at 20:05 UTC (4:05 PM ET / market close) Mon–Fri.
Stores a full portfolio state snapshot in Vercel KV (Upstash Redis) for:
  • Weekly push notification (Mon open vs Fri close performance)
  • Podcast enhancement (real weekly P&L data)
  • Historical portfolio value chart

Routes
  POST /api/snapshot   — take a new snapshot (requires CRON_SECRET header)
  GET  /api/snapshot   — retrieve last 90 days of snapshots

Snapshot accuracy
-----------------
Holdings come from computed_holdings + cash_positions in KV (saved by the
dashboard on every load/trade — always reflects actual current positions).
Prices come from /api/market (Yahoo Finance).
Any ticker in KV that is NOT yet in market.py's HOLDINGS list gets a
supplemental price fetch directly from Yahoo Finance so new positions are
captured automatically without any code changes.
"""
from __future__ import annotations
from http.server import BaseHTTPRequestHandler
import json
import os
import requests
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone, timedelta

# ── Config ────────────────────────────────────────────────────────────────────
KV_URL      = os.environ.get("KV_REST_API_URL", "")
KV_TOKEN    = os.environ.get("KV_REST_API_TOKEN", "")
CRON_SECRET = os.environ.get("CRON_SECRET", "")

MARKET_API   = (os.environ.get("SITE_URL") or "https://portfolio-pulse-dun.vercel.app").rstrip("/") + "/api/market"
SNAPSHOT_TTL = 95 * 86400   # 95 days (~3 months of daily history)

# ── Portfolio constants — keep in sync with api/market.py ─────────────────────
# Update CONTRIBUTIONS_CAD when adding fresh capital to any account.
# Update REALIZED_GAINS_CAD when closing a position.
# Update USD_BOOK_RATE only after a major rebalancing at a significantly different rate.
# Fallbacks only (KV wins whenever it has values). Last synced with the dashboard 2026-11-22.
CONTRIBUTIONS_CAD = {
    "TFSA":       44500.0,
    "Investment": 106000.0,
    "FHSA":       24000.0,
    "RRSP":       18763.0,
}
REALIZED_GAINS_CAD = 18982
USD_BOOK_RATE      = 1.3925

# Fallback cash positions — used only if dashboard has never saved cash_positions to KV.
# Values reflect current state after June 4 2026 transactions.
_CASH_FALLBACK = [
    {"ticker": "CASH·USD", "account": "TFSA",       "ccy": "USD", "amount": 344.41},
    {"ticker": "CASH·CAD", "account": "FHSA",       "ccy": "CAD", "amount": 24.34},
    {"ticker": "CASH·USD", "account": "Investment", "ccy": "USD", "amount": 301.38},
    {"ticker": "CASH·USD", "account": "RRSP",       "ccy": "USD", "amount": 653.26},
]

_YF_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
    "Accept": "*/*",
    "Referer": "https://finance.yahoo.com",
}


# ── Vercel KV (Upstash Redis) helpers ─────────────────────────────────────────

def _kv(cmd: list) -> dict:
    """Execute a single Redis command via Upstash REST API."""
    if not KV_URL or not KV_TOKEN:
        raise RuntimeError("KV_REST_API_URL / KV_REST_API_TOKEN not configured")
    r = requests.post(
        KV_URL,
        headers={"Authorization": f"Bearer {KV_TOKEN}",
                 "Content-Type":  "application/json"},
        json=cmd,
        timeout=10,
    )
    r.raise_for_status()
    return r.json()


def kv_set(key: str, value: dict, ttl_seconds: int = SNAPSHOT_TTL) -> None:
    _kv(["SET", key, json.dumps(value), "EX", ttl_seconds])


def kv_get(key: str) -> dict | None:
    result = _kv(["GET", key])
    raw = result.get("result")
    if raw is None:
        return None
    return json.loads(raw) if isinstance(raw, str) else raw


# ── Price helpers ──────────────────────────────────────────────────────────────

def _safe_float(val, default=None):
    try:
        f = float(val)
        return None if (f != f) else f
    except (TypeError, ValueError):
        return default


def _fetch_price(session, ticker: str):
    """Fetch current price + previous close from Yahoo Finance for a single ticker."""
    url = f"https://query2.finance.yahoo.com/v8/finance/chart/{ticker}?interval=1d&range=1d"
    try:
        r = session.get(url, headers=_YF_HEADERS, timeout=5)
        if not r.ok:
            return ticker, None
        data = r.json()
        result = data["chart"]["result"][0]
        meta   = result["meta"]
        closes = result.get("indicators", {}).get("quote", [{}])[0].get("close", [])
        closes = [c for c in closes if c is not None]
        curr = _safe_float(meta.get("regularMarketPrice") or (closes[-1] if closes else None))
        prev = _safe_float(
            meta.get("chartPreviousClose")
            or meta.get("previousClose")
            or (closes[-2] if len(closes) >= 2 else None)
        )
        if not curr:
            return ticker, None
        prev = prev or curr
        return ticker, {
            "price":      round(curr, 2),
            "prev":       round(prev, 2),
            "change":     round(curr - prev, 2),
            "change_pct": round((curr - prev) / prev * 100, 2),
        }
    except Exception:
        return ticker, None


# ── Portfolio computation from KV data ────────────────────────────────────────

def _compute_portfolio_kv(equity: list, cash: list, prices: dict, usdcad: float,
                           contributions: dict, realized_gains: float,
                           usd_book_rate: float) -> dict:
    """
    Compute portfolio totals from KV holdings (dynamic) + live prices.

    equity         : list from computed_holdings KV — {ticker, account, shares, ccy, cost_total, ...}
    cash           : list from cash_positions KV   — {ticker, account, ccy, amount}
    prices         : {ticker: {price, prev, ...}} from /api/market
    usdcad         : live USD/CAD rate
    contributions  : {account: cad_amount} — true cash deposited per account
    realized_gains : total realized P&L in CAD (active holdings + closed positions)
    usd_book_rate  : weighted-avg USD/CAD rate at purchase time (for FX impact calc)
    """
    accounts     = {k: 0.0 for k in contributions}
    total_value  = 0.0
    daily_change = 0.0
    usd_cost     = 0.0

    # ── Equity positions ──────────────────────────────────────────────────────
    for h in equity:
        ticker = h.get("ticker", "")
        if not ticker or ticker.upper().startswith("CASH"):
            continue

        acct   = h.get("account", "")
        shares = h.get("shares", 0) or 0
        ccy    = h.get("ccy", "USD")
        cost   = h.get("cost_total", 0) or 0

        if ccy == "USD":
            usd_cost += cost

        p = prices.get(ticker)
        if not p:
            continue   # price unavailable — position skipped (logged by caller)

        price      = p["price"]
        prev_price = p.get("prev") or price
        val        = price * shares
        prev_val   = prev_price * shares

        if ccy == "USD":
            val      *= usdcad
            prev_val *= usdcad

        if acct in accounts:
            accounts[acct] += val
        total_value  += val
        daily_change += val - prev_val

    # ── Cash positions ────────────────────────────────────────────────────────
    for c in cash:
        acct   = c.get("account", "")
        ccy    = c.get("ccy", "USD")
        amount = c.get("amount", 0) or 0
        val    = amount if ccy == "CAD" else amount * usdcad
        if acct in accounts:
            accounts[acct] += val
        total_value += val

    # ── Derived metrics ───────────────────────────────────────────────────────
    total_cost = sum(contributions.values())
    total_pnl  = total_value - total_cost
    fx_impact  = round(usd_cost * (usdcad - usd_book_rate))
    unrealized = round(total_pnl - realized_gains - fx_impact)
    base_val   = (total_value - daily_change) if total_value != daily_change else total_value

    return {
        "total_value":       round(total_value),
        "total_cost":        round(total_cost),
        "total_pnl":         round(total_pnl),
        "unrealized_gain":   unrealized,
        "realized_gain":     round(realized_gains),
        "fx_impact":         fx_impact,
        "roi_pct":           round(total_pnl / total_cost * 100, 2) if total_cost else 0,
        "daily_change":      round(daily_change),
        "daily_change_pct":  round(daily_change / base_val * 100, 2) if base_val else 0,
        "accounts":          {k: round(v) for k, v in accounts.items()},
        "account_cost":      {k: round(v) for k, v in contributions.items()},
    }


# ── Snapshot logic ─────────────────────────────────────────────────────────────

def _build_portfolio() -> tuple:
    """
    Compute current portfolio metrics from live prices + KV holdings.

    Returns (portfolio, prices, usdcad, source, tranches).

    Extracted from take_snapshot() so the persisted daily snapshot and the live
    widget read share exactly one implementation. Duplicating this math for the
    widget would let the two drift apart — the widget quoting one total while
    the dashboard hero quotes another — which is the single worst outcome for a
    number the user checks at a glance.

    This function performs no writes; persistence is the caller's job.
    """
    # ── 1. Live prices from market API ────────────────────────────────────────
    r = requests.get(MARKET_API, timeout=20)
    r.raise_for_status()
    market_data = r.json()
    prices  = dict(market_data.get("holdings", {}))   # copy — we may add to it
    usdcad  = float(market_data.get("usdcad") or 1.37)

    # ── 2. Current holdings from KV ───────────────────────────────────────────
    settings    = kv_get("user:settings") or {}
    kv_equity   = settings.get("computed_holdings", [])
    kv_cash     = settings.get("cash_positions", []) or _CASH_FALLBACK

    source = "kv_holdings"

    # ── 3. Read dynamic portfolio constants from KV (set by dashboard on every load) ──
    # Fall back to module-level hardcoded constants only on the very first run
    # before the dashboard has populated KV.
    tranches       = settings.get("benchmark_tranches") or []
    contributions  = settings.get("contributions_cad") or CONTRIBUTIONS_CAD
    realized_gains = settings.get("realized_gains_cad")
    if realized_gains is None:
        realized_gains = float(REALIZED_GAINS_CAD)
    else:
        realized_gains = float(realized_gains)
    usd_book_rate  = float(settings.get("usd_book_rate") or USD_BOOK_RATE)

    if not kv_equity:
        # First run or KV never populated — fall back to market API totals
        print("  [snapshot] ⚠ No computed_holdings in KV — using market API fallback")
        portfolio = market_data.get("portfolio", {})
        source    = "market_api_fallback"
    else:
        # ── 4. Fetch prices for any new tickers not yet in market API ─────────
        covered      = set(prices.keys())
        need_prices  = {
            h["ticker"] for h in kv_equity
            if h.get("ticker")
            and not h["ticker"].upper().startswith("CASH")
            and h["ticker"] not in covered
        }
        if need_prices:
            print(f"  [snapshot] Fetching prices for {len(need_prices)} "
                  f"new ticker(s): {sorted(need_prices)}")
            session = requests.Session()
            with ThreadPoolExecutor(max_workers=6) as ex:
                futs = {ex.submit(_fetch_price, session, t): t for t in need_prices}
                for fut in as_completed(futs):
                    ticker, data = fut.result()
                    if data:
                        prices[ticker] = data
                    else:
                        print(f"  [snapshot] ⚠ No price for {ticker} — position excluded")

        # ── 5. Recompute portfolio from KV holdings + live prices + live constants ──
        portfolio = _compute_portfolio_kv(
            kv_equity, kv_cash, prices, usdcad,
            contributions, realized_gains, usd_book_rate,
        )

    return portfolio, prices, usdcad, source, tranches


def take_snapshot() -> dict:
    """
    Take the daily snapshot and persist it to KV.

    Fully dynamic: adding or selling a position in the dashboard is automatically
    reflected at the next snapshot without any code changes.

    Falls back to the market API's pre-computed portfolio only if KV has no holdings yet.
    """
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    portfolio, prices, usdcad, source, tranches = _build_portfolio()

    # ── 6. Build snapshot ──────────────────────────────────────────────────────
    snapshot = {
        "date":             today,
        "timestamp":        datetime.now(timezone.utc).isoformat(),
        "total_value":      portfolio.get("total_value"),
        "total_pnl":        portfolio.get("total_pnl"),
        "roi_pct":          portfolio.get("roi_pct"),
        "daily_change":     portfolio.get("daily_change"),
        "daily_change_pct": portfolio.get("daily_change_pct"),
        "usdcad":           usdcad,
        "accounts":         portfolio.get("accounts", {}),
        "account_cost":     portfolio.get("account_cost", {}),
        "holdings_prices":  prices,
        "source":           source,
    }

    # ── 7. Persist to KV ──────────────────────────────────────────────────────
    kv_set(f"snapshot:{today}", snapshot)
    kv_set("snapshot:latest", {"date": today}, ttl_seconds=2 * 86400)

    # Permanent month-end point (overwritten each weekday, so the month's last
    # close wins). Daily keys expire after 95 days; charts and risk stats need
    # the whole history.
    kv_set(f"snapshot:month:{today[:7]}", {
        k: snapshot.get(k) for k in ("date", "total_value", "roi_pct", "daily_change", "accounts", "account_cost")
    }, ttl_seconds=10 * 365 * 86400)

    # Fridays: permanent weekly rollup (survives beyond 95-day daily TTL)
    dt = datetime.now(timezone.utc)
    if dt.weekday() == 4:
        iso_week = dt.isocalendar()
        week_key = f"snapshot:weekly:{iso_week[0]}-W{iso_week[1]:02d}"
        kv_set(week_key, snapshot, ttl_seconds=10 * 365 * 86400)

    # ── 8. Compound today's benchmark returns into benchmark:state ────────────
    try:
        bm_state = _update_benchmark_state(prices, today, tranches)
        kv_set("benchmark:state", bm_state, ttl_seconds=2 * 365 * 86400)
        print(
            f"  [snapshot] benchmark_state: "
            f"sp500={bm_state.get('sp500_val', 0):.0f} "
            f"tsx={bm_state.get('tsx_val', 0):.0f} "
            f"nasdaq={bm_state.get('nasdaq_val', 0):.0f}"
        )
    except Exception as exc:
        print(f"  [snapshot] ⚠ Failed to update benchmark_state: {exc}")

    print(
        f"  [snapshot] snapshot:{today} | "
        f"total=${portfolio.get('total_value', 0):,.0f} | "
        f"daily={portfolio.get('daily_change', 0):+,.0f} | "
        f"source={source}"
    )
    return snapshot


def compute_live() -> dict:
    """
    Current portfolio metrics priced right now, without persisting anything.

    Backs GET /api/snapshot?widget=1&live=1 so the home-screen widget can show
    intraday movement instead of the last stored snapshot. Deliberately writes
    nothing: a widget refresh must not consume KV write quota, and must never
    overwrite today_snapshot, which the dashboard owns.
    """
    portfolio, _prices, usdcad, source, _tranches = _build_portfolio()
    return {
        "total_value":      portfolio.get("total_value"),
        "total_pnl":        portfolio.get("total_pnl"),
        "roi_pct":          portfolio.get("roi_pct"),
        "daily_change":     portfolio.get("daily_change"),
        "daily_change_pct": portfolio.get("daily_change_pct"),
        "accounts":         portfolio.get("accounts", {}),
        "usdcad":           usdcad,
        "source":           source,
    }


def get_long_history(start=(2026, 6)) -> dict:
    """Points older than the daily window, from the permanent keys.

    Month-end keys (written since Nov 2026) plus the Friday weekly rollups,
    which go back further. The dashboard keeps the last weekday of each month,
    so a Friday rollup stands in for a month whose month-end key predates the
    feature. Starts at June 2026, where the hard-coded monthly history ends.
    """
    now = datetime.now(timezone.utc).date()
    keys, (y, m) = [], start
    while (y, m) <= (now.year, now.month):
        keys.append(f"snapshot:month:{y}-{m:02d}")
        y, m = (y + 1, 1) if m == 12 else (y, m + 1)
    d, weeks = datetime(start[0], start[1], 1).date(), []
    while d <= now:
        iy, iw, _ = d.isocalendar()
        k = f"snapshot:weekly:{iy}-W{iw:02d}"
        if k not in weeks:
            weeks.append(k)
        d += timedelta(days=7)
    out = {}
    try:
        res = _kv(["MGET", *keys, *weeks]).get("result") or []
    except Exception as exc:
        print(f"  [snapshot] long history unavailable: {exc}")
        return out
    for raw in res:
        if not raw:
            continue
        snap = json.loads(raw) if isinstance(raw, str) else raw
        if isinstance(snap, dict) and snap.get("date"):
            out[snap["date"]] = snap
    return out


# ── Backfill: rebuild snapshots for days the host was down ────────────────────
# While the site is offline (e.g. Vercel paused it) the 20:05 UTC snapshot never
# runs, so those days — and the month-end point the chart locks to — are missing.
# Past values can be rebuilt exactly: today's holdings and cash × that day's
# closing prices and USD/CAD. That is only right while nothing was bought, sold,
# split or contributed after the first rebuilt day, so such transactions block
# the backfill unless force=True.

_MOVES = {"BUY", "SELL", "SPLIT", "CONTRIBUTION", "CASH_DEPOSIT", "CASH_WITHDRAW"}


def fetch_daily_closes(session, ticker: str, start: str, end: str) -> dict:
    """{YYYY-MM-DD: close} from Yahoo for start..end (UTC trade dates)."""
    p1 = int(datetime.strptime(start, "%Y-%m-%d").replace(tzinfo=timezone.utc).timestamp()) - 10 * 86400
    p2 = int(datetime.strptime(end, "%Y-%m-%d").replace(tzinfo=timezone.utc).timestamp()) + 2 * 86400
    url = (f"https://query2.finance.yahoo.com/v8/finance/chart/{ticker}"
           f"?period1={p1}&period2={p2}&interval=1d")
    try:
        r = session.get(url, headers=_YF_HEADERS, timeout=10)
        res = r.json()["chart"]["result"][0]
        closes = res["indicators"]["quote"][0]["close"]
        return {datetime.fromtimestamp(t, tz=timezone.utc).strftime("%Y-%m-%d"): c
                for t, c in zip(res.get("timestamp") or [], closes) if c is not None}
    except Exception:
        return {}


def build_backfill(settings: dict, date_from: str, date_to: str, fetch, force: bool = False) -> dict:
    """Compute snapshots for every US trading day in [date_from, date_to]. Writes nothing.

    fetch(ticker, start, end) -> {date: close}. Returns {"snapshots": [...], "skipped": [...],
    "blocked_by": [...]} — blocked_by lists transactions that make today's holdings wrong
    for the requested days (the backfill refuses unless force).
    """
    txs = settings.get("transactions") or []
    blocking = [t for t in txs if t.get("type") in _MOVES and (t.get("date") or "") > date_from]
    if blocking and not force:
        return {"snapshots": [], "skipped": [], "blocked_by": [
            f"{t.get('date')} {t.get('type')} {t.get('ticker') or ''} {t.get('account')}".strip() for t in blocking]}

    equity = [h for h in (settings.get("computed_holdings") or []) if (h.get("shares") or 0) > 0]
    cash   = settings.get("cash_positions") or []
    contributions  = settings.get("contributions_cad") or CONTRIBUTIONS_CAD
    realized_gains = float(settings.get("realized_gains_cad") if settings.get("realized_gains_cad") is not None
                           else REALIZED_GAINS_CAD)
    usd_book_rate  = float(settings.get("usd_book_rate") or USD_BOOK_RATE)

    calendar = fetch("^GSPC", date_from, date_to)          # US trading days
    fx       = fetch("USDCAD=X", date_from, date_to)
    hist     = {h["ticker"]: fetch(h["ticker"], date_from, date_to) for h in equity}

    def on_or_before(series: dict, d: str):
        keys = sorted(k for k in series if k <= d)
        return (series[keys[-1]], keys[-1]) if keys else (None, None)

    days = sorted(d for d in calendar if date_from <= d <= date_to)
    out, skipped = [], []
    for d in days:
        usdcad, _ = on_or_before(fx, d)
        if not usdcad:
            skipped.append(f"{d}: no USD/CAD"); continue
        prices, missing = {}, []
        for t, series in hist.items():
            px, px_day = on_or_before(series, d)
            prev, _ = on_or_before(series, (datetime.strptime(px_day, "%Y-%m-%d") - timedelta(days=1)).strftime("%Y-%m-%d")) if px_day else (None, None)
            if px is None:
                missing.append(t); continue
            prices[t] = {"price": round(px, 4), "prev": round(prev or px, 4)}
        if missing:
            skipped.append(f"{d}: no price for {', '.join(sorted(set(missing)))}"); continue
        port = _compute_portfolio_kv(equity, cash, prices, float(usdcad), contributions,
                                     realized_gains, usd_book_rate)
        out.append({
            "date": d, "timestamp": datetime.now(timezone.utc).isoformat(),
            "total_value": port.get("total_value"), "total_pnl": port.get("total_pnl"),
            "roi_pct": port.get("roi_pct"), "daily_change": port.get("daily_change"),
            "daily_change_pct": port.get("daily_change_pct"), "usdcad": round(float(usdcad), 4),
            "accounts": port.get("accounts", {}), "account_cost": port.get("account_cost", {}),
            "holdings_prices": prices, "source": "backfill",
        })
    return {"snapshots": out, "skipped": skipped, "blocked_by": []}


def write_backfill(snaps: list, overwrite: bool = False) -> dict:
    """Store rebuilt snapshots like the daily job does; never replaces a real one unless overwrite."""
    written, kept = [], []
    for snap in snaps:
        d = snap["date"]
        if not overwrite and kv_get(f"snapshot:{d}"):
            kept.append(d); continue
        kv_set(f"snapshot:{d}", snap)
        written.append(d)
        month_key = f"snapshot:month:{d[:7]}"
        cur = kv_get(month_key) or {}
        if (cur.get("date") or "") <= d:
            kv_set(month_key, {k: snap.get(k) for k in ("date", "total_value", "roi_pct", "daily_change",
                                                        "accounts", "account_cost")},
                   ttl_seconds=10 * 365 * 86400)
        dt = datetime.strptime(d, "%Y-%m-%d")
        if dt.weekday() == 4:
            iy, iw, _ = dt.isocalendar()
            wk = f"snapshot:weekly:{iy}-W{iw:02d}"
            if overwrite or not kv_get(wk):
                kv_set(wk, snap, ttl_seconds=10 * 365 * 86400)
    return {"written": written, "kept_existing": kept}


def get_recent_snapshots(days: int = 8) -> dict:
    """
    Return up to `days` days of snapshots keyed by date string.
    Used by the podcast generator and weekly push notification.
    """
    today = datetime.now(timezone.utc).date()
    dates = [(today - timedelta(days=i)).isoformat() for i in range(days)]
    result = {}
    # One MGET instead of `days` sequential GETs: each round trip to the database
    # costs ~0.3 s from a hosted server, so 90 GETs took ~27 s on a cold page load.
    try:
        raws = _kv(["MGET", *[f"snapshot:{d}" for d in dates]]).get("result") or []
    except Exception:
        raws = None
    if raws is None or len(raws) != len(dates):          # fall back to the slow path
        for d in dates:
            snap = kv_get(f"snapshot:{d}")
            if snap:
                result[d] = snap
        return result
    for d, raw in zip(dates, raws):
        if raw is None:
            continue
        try:
            snap = json.loads(raw) if isinstance(raw, str) else raw
        except ValueError:
            continue
        if snap:
            result[d] = snap
    return result


def _update_benchmark_state(prices: dict, today: str, tranches: list = None) -> dict:
    """
    Compound today's EOD benchmark returns into the stored benchmark_state.
    Called once per day at market close via take_snapshot().

    benchmark:state holds true contribution-weighted values:
      • *_base  — the compounding component (all contributions up to the first
                  tranche date), grows daily via index % returns.
      • *_val   — base + live tranche values = total benchmark market value.

    Each tranche in `tranches` represents a dated contribution with the index
    price at deposit time, so its current value = (amount / entry_price) * today_price.
    """
    try:
        current = kv_get("benchmark:state") or {}
    except Exception:
        current = {}

    SEED_BASES = {
        "sp500_base":  208478.0,
        "tsx_base":    201435.0,
        "nasdaq_base": 213384.0,
        "ref_contrib": 162632.0,
    }

    # Bootstrap: use existing state if initialised; migrate old *_val-only states.
    if current.get("ref_contrib"):
        state = dict(current)
        if "sp500_base" not in state:
            state["sp500_base"]  = state.get("sp500_val",  SEED_BASES["sp500_base"])
            state["tsx_base"]    = state.get("tsx_val",    SEED_BASES["tsx_base"])
            state["nasdaq_base"] = state.get("nasdaq_val", SEED_BASES["nasdaq_base"])
    else:
        state = dict(SEED_BASES)

    BENCH = {
        "sp500":  ("^GSPC",   "sp500_price"),
        "tsx":    ("^GSPTSE", "tsx_price"),
        "nasdaq": ("^IXIC",   "nasdaq_price"),
    }

    for bench, (ticker, tranche_price_key) in BENCH.items():
        base_key = f"{bench}_base"
        val_key  = f"{bench}_val"
        p        = prices.get(ticker)

        # 1. Compound base daily by today's index % move
        if p and p.get("change_pct") is not None:
            old_base = float(state.get(base_key) or SEED_BASES[base_key])
            state[base_key] = round(old_base * (1 + p["change_pct"] / 100), 2)

        # 2. Compute live value of each dated contribution tranche
        today_price = (p or {}).get("price")
        tranche_val = 0.0
        if today_price and tranches:
            for t in tranches:
                entry = t.get(tranche_price_key)
                if entry and entry > 0:
                    tranche_val += (t["amount"] / entry) * today_price

        # 3. Total = compounded base + live tranche value
        state[val_key] = round(state[base_key] + tranche_val, 2)

    state["last_updated"] = today
    return state


def compute_weekly_summary(snapshots: dict) -> dict:
    """
    Given a dict of {date: snapshot}, compute Mon–Fri weekly performance.
    Returns a summary dict suitable for push notification or podcast context.
    """
    if not snapshots:
        return {}

    sorted_dates = sorted(snapshots.keys())
    oldest = snapshots[sorted_dates[0]]
    newest = snapshots[sorted_dates[-1]]

    start_val = oldest.get("total_value") or 0
    end_val   = newest.get("total_value") or 0
    week_gain = end_val - start_val
    week_pct  = (week_gain / start_val * 100) if start_val else 0

    acct_start = oldest.get("accounts", {})
    acct_end   = newest.get("accounts", {})
    acct_delta = {
        acct: round(acct_end.get(acct, 0) - acct_start.get(acct, 0))
        for acct in acct_end
    }

    return {
        "period_start":   sorted_dates[0],
        "period_end":     sorted_dates[-1],
        "days_tracked":   len(sorted_dates),
        "start_value":    round(start_val),
        "end_value":      round(end_val),
        "week_gain_cad":  round(week_gain),
        "week_gain_pct":  round(week_pct, 2),
        "account_deltas": acct_delta,
        "start_usdcad":   oldest.get("usdcad"),
        "end_usdcad":     newest.get("usdcad"),
    }


# ── Request handler ────────────────────────────────────────────────────────────

class handler(BaseHTTPRequestHandler):

    def do_OPTIONS(self):
        self.send_response(200)
        self._cors()
        self.end_headers()

    def do_POST(self):
        """Take a new snapshot — called by cron-job.org via GitHub Actions."""
        if not self._auth():
            return
        try:
            length = int(self.headers.get("Content-Length") or 0)
            body = json.loads(self.rfile.read(length) or b"{}") if length else {}
        except Exception:
            body = {}
        if body.get("action") == "backfill":
            # {"action":"backfill","from":"2026-11-24","to":"2026-12-23","dry_run":true,"force":false}
            try:
                settings = kv_get("user:settings") or {}
                to = body.get("to") or datetime.now(timezone.utc).strftime("%Y-%m-%d")
                session = requests.Session()
                res = build_backfill(settings, body["from"], to,
                                     lambda t, a, b: fetch_daily_closes(session, t, a, b),
                                     force=bool(body.get("force")))
                if res["blocked_by"]:
                    self._respond(409, {"ok": False, "error": "transactions after the start date",
                                        "blocked_by": res["blocked_by"]})
                    return
                summary = [{"date": s["date"], "total_value": s["total_value"]} for s in res["snapshots"]]
                if body.get("dry_run"):
                    self._respond(200, {"ok": True, "dry_run": True, "days": summary, "skipped": res["skipped"]})
                    return
                w = write_backfill(res["snapshots"], overwrite=bool(body.get("overwrite")))
                self._respond(200, {"ok": True, "days": summary, "skipped": res["skipped"], **w})
            except Exception as exc:
                self._respond(500, {"error": str(exc)})
            return
        try:
            snap = take_snapshot()
            self._respond(200, {
                "ok":          True,
                "date":        snap["date"],
                "total_value": snap["total_value"],
                "source":      snap.get("source"),
            })
        except Exception as exc:
            print(f"  [snapshot] POST error: {exc}")
            self._respond(500, {"error": str(exc)})

    def do_GET(self):
        """Return recent snapshots for charts — public, no auth required.
        Returns up to 90 days of daily data for the portfolio value/ROI charts.
        Injects today_snapshot from KV settings when the cron hasn't fired yet today,
        so charts update on every dashboard refresh rather than once per day.
        """
        try:
            snaps = get_recent_snapshots(days=90)

            # If no cron snapshot for today yet, inject the dashboard's live value
            today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
            if today not in snaps:
                try:
                    settings = kv_get("user:settings") or {}
                    ts = settings.get("today_snapshot", {})
                    if ts and ts.get("date") == today and ts.get("total_value"):
                        snaps[today] = ts
                except Exception:
                    pass   # don't let a KV read failure break the whole GET

            # ?widget=1 — compact payload for the iOS home-screen widget.
            # The full response is ~150 KB; a widget refreshing every 15 min on
            # cellular has no use for 90 days of per-account history, so this
            # returns only the headline figures plus a short sparkline series.
            # Same data, same source — just trimmed.
            if "widget=1" in (self.path or ""):
                payload = self._widget_payload(snaps)
                # &live=1 re-prices the portfolio now rather than reporting the
                # last stored snapshot. The sparkline stays snapshot-derived —
                # it is daily history — so only the headline figures change.
                # A live failure (Yahoo throttling, timeout) falls back to the
                # snapshot figures rather than erroring: slightly stale beats a
                # blank widget.
                if "live=1" in (self.path or "") and payload.get("ok"):
                    try:
                        live = compute_live()
                        if live.get("total_value") is not None:
                            payload.update({
                                "value":    live["total_value"],
                                "day":      live.get("daily_change"),
                                "day_pct":  live.get("daily_change_pct"),
                                "pnl":      live.get("total_pnl"),
                                "roi_pct":  live.get("roi_pct"),
                                "accounts": live.get("accounts") or payload.get("accounts", {}),
                                "live":     True,
                            })
                            # Keep the sparkline ending at the live value so the
                            # chart's last point agrees with the number above it.
                            if payload.get("spark"):
                                payload["spark"][-1] = live["total_value"]
                    except Exception as exc:
                        print(f"  [snapshot] live compute failed, using snapshot: {exc}")
                payload.setdefault("live", False)
                self._respond(200, payload)
                return

            summary = compute_weekly_summary(snaps)
            chart_snaps = {**get_long_history(), **snaps}   # daily wins where both exist
            chart_points = [
                {
                    "date":         d,
                    "total_value":  chart_snaps[d].get("total_value"),
                    "roi_pct":      chart_snaps[d].get("roi_pct"),
                    "daily_change": chart_snaps[d].get("daily_change"),
                    "accounts":     chart_snaps[d].get("accounts", {}),
                    "account_cost": chart_snaps[d].get("account_cost", {}),
                }
                for d in sorted(chart_snaps.keys())
            ]
            self._respond(200, {
                "snapshots":      snaps,
                "count":          len(snaps),
                "weekly_summary": summary,
                "chart_points":   chart_points,
            })
        except Exception as exc:
            print(f"  [snapshot] GET error: {exc}")
            self._respond(500, {"error": str(exc)})

    @staticmethod
    def _widget_payload(snaps: dict) -> dict:
        """Headline figures + a 30-point sparkline, for the Scriptable widget."""
        dates = sorted(snaps.keys())
        if not dates:
            return {"ok": False, "error": "no snapshots"}
        latest = snaps[dates[-1]]
        spark = [
            snaps[d].get("total_value")
            for d in dates[-30:]
            if snaps[d].get("total_value") is not None
        ]

        # The newest entry is often today_snapshot — a partial record the
        # dashboard writes before the cron takes a full one, carrying value and
        # roi_pct but no total_pnl. Reconstruct P&L rather than falling back to
        # yesterday's figure, which would disagree with the value beside it.
        #
        # Preferred: cost basis carried forward from the last complete snapshot
        # (cost = value - pnl), then pnl = today's value - cost. That is exact.
        # Deriving from roi_pct instead loses a couple of dollars, because
        # roi_pct is stored rounded to two decimals — and a widget that says
        # $132,908 next to an app that says $132,910 reads as a bug.
        #
        # Fallback: the roi_pct derivation, used when no complete snapshot is
        # available or when the carried-forward cost disagrees with today's
        # roi_pct — which is what happens if contributions changed today, making
        # the old cost basis wrong.
        pnl = latest.get("total_pnl")
        roi = latest.get("roi_pct")
        val = latest.get("total_value")

        if pnl is None and val is not None:
            roi_based = (
                val * roi / (100 + roi)
                if roi is not None and (100 + roi) != 0
                else None
            )
            cost = next(
                (
                    snaps[d]["total_value"] - snaps[d]["total_pnl"]
                    for d in reversed(dates)
                    if snaps[d].get("total_value") is not None
                    and snaps[d].get("total_pnl") is not None
                ),
                None,
            )
            cost_based = val - cost if cost is not None else None

            if cost_based is not None and (
                roi_based is None or abs(cost_based - roi_based) <= max(50, abs(roi_based) * 0.005)
            ):
                pnl = round(cost_based)
            elif roi_based is not None:
                pnl = round(roi_based)

        return {
            "ok":       True,
            "date":     dates[-1],
            "value":    val,
            "day":      latest.get("daily_change"),
            "day_pct":  latest.get("daily_change_pct"),
            "pnl":      pnl,
            "roi_pct":  roi,
            "accounts": latest.get("accounts", {}),
            "spark":    spark,
        }

    def _auth(self) -> bool:
        """Verify CRON_SECRET Bearer token."""
        if not CRON_SECRET:
            return True   # dev mode — no secret configured
        auth = self.headers.get("Authorization", "")
        if auth != f"Bearer {CRON_SECRET}":
            self._respond(401, {"error": "Unauthorized"})
            return False
        return True

    def _respond(self, code: int, body: dict):
        b = json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type",   "application/json")
        self.send_header("Content-Length", str(len(b)))
        self._cors()
        self.end_headers()
        self.wfile.write(b)

    def _cors(self):
        self.send_header("Access-Control-Allow-Origin",  "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type, Authorization")

    def log_message(self, fmt, *args):
        pass
