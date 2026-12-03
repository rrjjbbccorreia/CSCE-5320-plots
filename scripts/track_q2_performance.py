"""
Tracks Q2 / strategic (fundamental) portfolio performance versus SPY using closing prices.

Reads   data/q2_history.json                (written by check_q2_changes.py)
        data/q2_tracking_config.json        (tracking start date + benchmark)
Writes  data/q2_performance.json              (read by the website)

How returns are measured
------------------------
* Each entry in q2_history.json is one "period".
* A period starts at the last closing price BEFORE the change date (the change
  is decided before that day's open, so this is the price it could be acted on
  at) and ends at the starting close of the next period. The newest period
  runs to the latest available close.
* Portfolio return = buy-and-hold at the weights recorded in the history entry.
  No rebalancing inside a period.
* Cumulative return = every period's return chain-linked together.
* The benchmark (SPY) is measured over exactly the same dates.
* Closing prices, price only: no dividends, transaction costs, taxes or slippage.

This script never modifies q2_history.json or q2_changed.flag.
Run from the repo root.
"""

import json
import os
import sys
import time
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pandas as pd
import yfinance as yf

HISTORY_FILE = "data/q2_history.json"
CONFIG_FILE  = "data/q2_tracking_config.json"
OUTPUT_FILE  = "data/q2_performance.json"

DEFAULT_BENCHMARK = "SPY"
LOOKBACK_DAYS     = 10   # extra days before the first start date so a baseline close always exists


# ==================== FILE HELPERS ====================
def load_json(path, default=None):
    if not os.path.exists(path):
        return default
    try:
        with open(path, "r") as f:
            return json.load(f)
    except Exception as e:
        print(f"ERROR reading {path}: {e}")
        sys.exit(1)


def save_json(path, data):
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    with open(path, "w") as f:
        json.dump(data, f, indent=2)


def write_if_changed(result):
    """Skip the write when nothing but the 'updated' stamp differs (weekends/holidays)."""
    old = load_json(OUTPUT_FILE, None)
    if old is not None:
        strip = lambda d: {k: v for k, v in d.items() if k != "updated"}
        if strip(old) == strip(result):
            print("No change in performance data - file left untouched")
            return
    save_json(OUTPUT_FILE, result)
    print(f"Saved {OUTPUT_FILE}")


# ==================== HISTORY + CONFIG ====================
def valid_date(s):
    try:
        datetime.strptime(str(s), "%Y-%m-%d")
        return True
    except ValueError:
        return False


def normalize_entries(history, source="recorded"):
    """
    source "recorded"  -> use each entry's "date" (the day the change was detected)
    source "entryDate" -> use each entry's "entryDate" (the intended entry date), falling back to "date"
    """
    entries = []
    for e in history.get("history", []):
        if source == "entryDate" and valid_date(e.get("entryDate")):
            e = dict(e, date=e["entryDate"])
        picks = [str(t).strip().upper() for t in e.get("picks", []) if str(t).strip()]
        if not e.get("date") or not picks:
            continue
        raw = e.get("weights", {}) or {}
        weights = {}
        for t in picks:
            try:
                weights[t] = float(raw.get(t, 0))
            except (TypeError, ValueError):
                weights[t] = 0.0
        if sum(weights.values()) <= 0:
            weights = {t: 100.0 / len(picks) for t in picks}   # no weights recorded: equal weight
        entries.append({
            "date":    e["date"],
            "addedAt": e.get("addedAt", ""),
            "picks":   picks,
            "weights": weights,
        })
    entries.sort(key=lambda x: (x["date"], x["addedAt"]))
    return entries


def load_config(entries):
    config = load_json(CONFIG_FILE, {}) or {}
    config.setdefault("benchmark", DEFAULT_BENCHMARK)
    config.setdefault("trackingStartDate", None)
    config.setdefault("startDateSource", "recorded")

    if not config["trackingStartDate"] and entries:
        # Lock in the most recent change as the starting point so later
        # changes accumulate on top of it instead of resetting it.
        config["trackingStartDate"] = entries[-1]["date"]
        save_json(CONFIG_FILE, config)
        print(f"trackingStartDate was empty - locked in as {config['trackingStartDate']}")
    return config


def build_segments(entries, start):
    """
    The portfolio in effect on the start date begins the first segment (at the
    start date); every later history entry begins a new segment on its own date.
    """
    def seg(e, begins):
        return {"changeDate": e["date"], "start": begins, "weights": e["weights"]}

    before = [e for e in entries if e["date"] <= start]
    after  = [e for e in entries if e["date"] > start]

    segments = []
    if before:
        segments.append(seg(before[-1], start))
    segments += [seg(e, e["date"]) for e in after]
    return segments


# ==================== PRICES ====================
def fetch_close_series(ticker, start, end):
    """Daily closes (split-adjusted, NOT dividend-adjusted). Returns None on failure."""
    for attempt in range(3):
        try:
            df = yf.Ticker(ticker).history(start=start, end=end,
                                           auto_adjust=False, actions=False)
            if df is not None and not df.empty and "Close" in df.columns:
                s   = df["Close"].dropna().astype(float)
                idx = pd.to_datetime(s.index)
                if idx.tz is not None:
                    idx = idx.tz_localize(None)
                s.index = idx.normalize()
                return s[~s.index.duplicated(keep="last")].sort_index()
            print(f"  {ticker}: no data returned (attempt {attempt + 1})")
        except Exception as e:
            print(f"  {ticker}: {e} (attempt {attempt + 1})")
        time.sleep(2 * (attempt + 1))
    return None


def drop_unfinished_session(series, now_utc):
    """If the 4pm ET close hasn't settled yet, drop today's row so only true closes are used."""
    now_et = now_utc.astimezone(ZoneInfo("America/New_York"))
    if (now_et.hour, now_et.minute) < (16, 15):
        series = series[series.index < pd.Timestamp(now_et.date())]
    return series


def build_frame(closes, benchmark):
    """One row per trading day (SPY's calendar); gaps in other tickers carry the last close forward."""
    cal = closes[benchmark].index
    return pd.DataFrame(closes).sort_index().ffill().reindex(cal)


# ==================== CALCULATION ====================
def last_before(cal, date_str):
    """Last trading day strictly before date_str (the prior close)."""
    pos = cal.searchsorted(pd.Timestamp(date_str), side="left") - 1
    return cal[pos] if pos >= 0 else None


def r2(v):
    return round(float(v), 2)


def compute_performance(segments, frame, benchmark):
    cal      = frame.index
    warnings = []

    # Baseline close for each segment
    based = []
    for seg in segments:
        b = last_before(cal, seg["start"])
        if b is None:
            warnings.append(f"No price data before {seg['start']} - that period was skipped.")
            continue
        based.append((seg, b))

    # Each period ends where the next one begins; the newest runs to the latest close
    resolved = []
    for i, (seg, b) in enumerate(based):
        is_last = i == len(based) - 1
        end     = cal[-1] if is_last else based[i + 1][1]
        if not is_last and end <= b:
            continue   # superseded by another change on the same trading day
        resolved.append((seg, b, end, is_last))

    periods = []
    cum_p = cum_b = 1.0

    for seg, b, end, is_last in resolved:
        usable, excluded = [], []
        for ticker, weight in seg["weights"].items():
            if ticker in frame.columns:
                p0, p1 = frame.at[b, ticker], frame.at[end, ticker]
            else:
                p0 = p1 = float("nan")
            if pd.isna(p0) or pd.isna(p1) or p0 <= 0:
                excluded.append(ticker)
            else:
                usable.append((ticker, weight, float(p0), float(p1)))

        total_w = sum(w for _, w, _, _ in usable)
        if not usable or total_w <= 0:
            warnings.append(f"No usable price data for the period starting {b:%Y-%m-%d} - skipped.")
            continue
        for t in excluded:
            warnings.append(f"{t} excluded from the period starting {b:%Y-%m-%d}: no price data "
                            f"(remaining holdings re-weighted).")

        p_ret = sum((w / total_w) * (p1 / p0 - 1.0) for _, w, p0, p1 in usable)
        b0, b1 = float(frame.at[b, benchmark]), float(frame.at[end, benchmark])
        b_ret  = b1 / b0 - 1.0

        cum_p *= 1.0 + p_ret
        cum_b *= 1.0 + b_ret

        periods.append({
            "changeDate":             seg["changeDate"],
            "startDate":              b.strftime("%Y-%m-%d"),
            "endDate":                end.strftime("%Y-%m-%d"),
            "status":                 "open" if is_last else "closed",
            "portfolioReturnPct":     r2(p_ret * 100),
            "benchmarkReturnPct":     r2(b_ret * 100),
            "differencePct":          r2((p_ret - b_ret) * 100),
            "cumulativePortfolioPct": r2((cum_p - 1) * 100),
            "cumulativeBenchmarkPct": r2((cum_b - 1) * 100),
            "holdings": [
                {"ticker":     t,
                 "weightPct":  r2(w),
                 "startPrice": r2(p0),
                 "endPrice":   r2(p1),
                 "returnPct":  r2((p1 / p0 - 1.0) * 100)}
                for t, w, p0, p1 in usable
            ],
            "excluded": excluded,
        })

    cumulative = None
    if periods:
        cumulative = {
            "startDate":          periods[0]["startDate"],
            "endDate":            periods[-1]["endDate"],
            "portfolioReturnPct": periods[-1]["cumulativePortfolioPct"],
            "benchmarkReturnPct": periods[-1]["cumulativeBenchmarkPct"],
            "differencePct":      r2(((cum_p - 1) - (cum_b - 1)) * 100),
        }

    return periods, cumulative, warnings


# ==================== MAIN ====================
def main(now_utc=None):
    now_utc = now_utc or datetime.now(timezone.utc)
    print(f"Tracking Q2 performance at {now_utc:%Y-%m-%d %H:%M UTC}")

    history = load_json(HISTORY_FILE, None)
    if history is None:
        print(f"ERROR: {HISTORY_FILE} not found")
        sys.exit(1)

    raw_cfg   = load_json(CONFIG_FILE, {}) or {}
    entries   = normalize_entries(history, raw_cfg.get("startDateSource", "recorded"))
    config    = load_config(entries)
    benchmark = str(config["benchmark"]).upper()
    stamp     = now_utc.strftime("%Y-%m-%d %H:%M UTC")

    if not entries:
        write_if_changed({
            "updated": stamp, "benchmark": benchmark, "trackingStart": None,
            "latestCloseDate": None, "cumulative": None, "periods": [], "warnings": [],
            "message": "No portfolio history yet - tracking begins after the first recorded change."
        })
        return

    start = config["trackingStartDate"]
    try:
        datetime.strptime(start, "%Y-%m-%d")
    except ValueError:
        print(f"ERROR: trackingStartDate '{start}' must look like 2026-12-01")
        sys.exit(1)

    segments = build_segments(entries, start)
    tickers  = sorted({t for s in segments for t in s["weights"]} | {benchmark})
    print(f"Tracking from {start} - {len(segments)} segment(s), {len(tickers)} tickers")

    fetch_start = (datetime.strptime(segments[0]["start"], "%Y-%m-%d")
                   - timedelta(days=LOOKBACK_DAYS)).strftime("%Y-%m-%d")
    fetch_end   = (now_utc + timedelta(days=1)).strftime("%Y-%m-%d")   # end is exclusive

    closes = {}
    for t in tickers:
        s = fetch_close_series(t, fetch_start, fetch_end)
        if s is not None and not s.empty:
            closes[t] = drop_unfinished_session(s, now_utc)
        time.sleep(0.3)

    if benchmark not in closes or closes[benchmark].empty:
        print(f"ERROR: could not get {benchmark} prices - leaving the existing file unchanged")
        sys.exit(1)

    frame = build_frame(closes, benchmark)
    periods, cumulative, warnings = compute_performance(segments, frame, benchmark)

    result = {
        "updated":         stamp,
        "benchmark":       benchmark,
        "trackingStart":   start,
        "latestCloseDate": frame.index[-1].strftime("%Y-%m-%d"),
        "cumulative":      cumulative,
        "periods":         periods,
        "warnings":        warnings,
    }
    if not periods:
        result["message"] = "Not enough price data yet - tracking will appear after the next close."

    for p in periods:
        print(f"  {p['startDate']} -> {p['endDate']} [{p['status']}]  "
              f"portfolio {p['portfolioReturnPct']:+.2f}%  {benchmark} {p['benchmarkReturnPct']:+.2f}%  "
              f"cumulative {p['cumulativePortfolioPct']:+.2f}% vs {p['cumulativeBenchmarkPct']:+.2f}%")
    for w in warnings:
        print(f"  WARNING: {w}")

    write_if_changed(result)


if __name__ == "__main__":
    main()
