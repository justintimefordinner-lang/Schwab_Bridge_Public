#!/usr/bin/env python3
"""
fetch_earnings.py — populate data/earnings.json with next-earnings dates.

Schwab's market-data API does not expose earnings dates, so the AM report reads them
from a small file: data/earnings.json = {"AMD": "2026-07-29", ...}. This optional
helper fills that file from Yahoo via yfinance. It is best-effort and unofficial — if
it can't reach a symbol it leaves any existing date in place rather than wiping it, so
a hand-maintained file degrades gracefully. The main report never imports this; it only
ever reads the JSON, so a yfinance breakage can't affect the briefing.

    pip install yfinance
    python fetch_earnings.py          # refresh the approved names and everything held
    python fetch_earnings.py AMD MU   # refresh just these

The bridge also runs the full refresh by itself once a day (daily(), called from
auto_push), so an install that never touches a shell keeps its dates current.
EARNINGS_DAILY=0 in the bridge's .env turns that off.

If you'd rather maintain dates by hand (or paste from another source), just edit
data/earnings.json directly — the format is {"TICKER": "YYYY-MM-DD"}.
"""
from __future__ import annotations

import json
import os
import sys
import threading
import time
from datetime import date, datetime, timezone

from dotenv import load_dotenv

from research_sync import _app_data_dir, load_approved

load_dotenv()   # pull APP_DATA_DIR (and friends) from .env, like the other scripts

EARNINGS_FILE = "earnings.json"


def _next_earnings(sym: str):
    """Next future earnings date for `sym` as 'YYYY-MM-DD', or None."""
    import yfinance as yf

    t = yf.Ticker(sym)
    candidates: list[date] = []

    # newer yfinance: .calendar is a dict with an 'Earnings Date' list
    try:
        cal = t.calendar
        if isinstance(cal, dict):
            for d in cal.get("Earnings Date", []) or []:
                candidates.append(d if isinstance(d, date) else datetime.fromisoformat(str(d)).date())
    except Exception:
        pass

    # fallback: the earnings-dates table (past + upcoming)
    if not candidates:
        try:
            df = t.get_earnings_dates(limit=12)
            if df is not None:
                for idx in df.index:
                    d = idx.date() if hasattr(idx, "date") else None
                    if d:
                        candidates.append(d)
        except Exception:
            pass

    today = date.today()
    future = sorted(d for d in candidates if d >= today)
    return future[0].isoformat() if future else None


def _held_symbols(data_dir: str) -> list[str]:
    """Stocks held, or with an option on, in any account the dashboard shows: the base
    snapshot and each bridge's subfolder. Funds have no report and simply come back empty."""
    out: set[str] = set()
    paths = [os.path.join(data_dir, "snapshot.json")]
    try:
        paths += [os.path.join(data_dir, d, "snapshot.json") for d in sorted(os.listdir(data_dir)) if os.path.isdir(os.path.join(data_dir, d))]
    except OSError:
        pass
    for p in paths:
        try:
            with open(p, encoding="utf-8") as f:
                snap = json.load(f)
        except (OSError, json.JSONDecodeError):
            continue
        accounts = snap.get("data") if isinstance(snap, dict) else None
        for acct in (accounts.values() if isinstance(accounts, dict) else []):
            if not isinstance(acct, dict):
                continue
            for row in (acct.get("equities") or []) + (acct.get("options") or []):
                sym = str((row or {}).get("symbol") or "").strip().upper()
                # plain tickers only; a five-letter symbol ending in XX is a money-market fund
                if sym and sym.replace(".", "").isalpha() and len(sym) <= 6 and not (len(sym) == 5 and sym.endswith("XX")):
                    out.add(sym)
    return sorted(out)


def main(argv: list[str], pause: float = 0.0) -> dict | None:
    data_dir = _app_data_dir()
    path = os.path.join(data_dir, EARNINGS_FILE)

    # No tickers named: the approved list plus everything held.
    symbols = [s.upper() for s in argv[1:]] or sorted(set(load_approved(data_dir)) | set(_held_symbols(data_dir)))
    found: dict[str, str] = {}
    missed: list[str] = []
    for sym in symbols:
        try:
            d = _next_earnings(sym)
        except ModuleNotFoundError:
            print("yfinance not installed — run: pip install yfinance")
            return None
        except Exception:
            d = None
        if d:
            found[sym] = d
        else:
            missed.append(sym)
        if pause > 0:
            time.sleep(pause)

    # Read the file only now and swap it in whole: the dashboard also writes dates into it
    # (from Sensa Market, when connected), and a lookup of the full list takes a minute or two.
    try:
        with open(path, encoding="utf-8") as f:
            existing = json.load(f)
        if not isinstance(existing, dict):
            existing = {}
    except (OSError, json.JSONDecodeError):
        existing = {}
    existing.update(found)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(dict(sorted(existing.items())), f, indent=2)
    os.replace(tmp, path)

    print("Wrote %s  (%d updated, %d unchanged/missing)" % (path, len(found), len(missed)), flush=True)
    if missed:
        print("  no date found for:", ", ".join(missed), flush=True)
    return {"asked": len(symbols), "updated": len(found), "missed": missed}


# ---- the daily run (auto_push calls daily() every few minutes) ------------------------------
STAMP_FILE = "earnings-fetch.json"   # when the last full lookup ran, and what it found
STALE_HOURS = 20                      # a full lookup at most once in this many hours
_worker: threading.Thread | None = None


def _stamp_age_hours(data_dir: str) -> float | None:
    try:
        with open(os.path.join(data_dir, STAMP_FILE), encoding="utf-8") as f:
            at = datetime.fromisoformat(json.load(f)["fetchedAt"])
        return (datetime.now(timezone.utc) - at).total_seconds() / 3600
    except Exception:
        return None


def _daily_run(data_dir: str, log) -> None:
    try:
        res = main(["fetch_earnings.py"], pause=0.3)
        if res is None:
            return
        # Nothing found for anyone means Yahoo was unreachable: leave no stamp, so the next look tries again.
        if res["updated"] > 0:
            tmp = os.path.join(data_dir, STAMP_FILE + ".tmp")
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump({"fetchedAt": datetime.now(timezone.utc).isoformat(timespec="seconds"), "source": "yahoo", **res}, f, indent=2)
            os.replace(tmp, os.path.join(data_dir, STAMP_FILE))
        log(f"earnings: {res['updated']} of {res['asked']} dates refreshed from Yahoo" + ("" if res["updated"] else " (nothing came back; will try again)"))
    except Exception as exc:  # noqa: BLE001
        log(f"earnings: daily lookup failed ({exc})")


def daily(log=print) -> bool:
    """Refresh every date once a day, on a thread of its own so a slow Yahoo never holds up
    the bridge's other work. Returns True when a lookup was started. EARNINGS_DAILY=0 turns it off."""
    global _worker
    if (os.environ.get("EARNINGS_DAILY") or "1").strip() == "0":
        return False
    if _worker is not None and _worker.is_alive():
        return False
    data_dir = _app_data_dir()
    age = _stamp_age_hours(data_dir)
    if age is not None and 0 <= age < STALE_HOURS:
        return False
    _worker = threading.Thread(target=_daily_run, args=(data_dir, log), name="earnings-daily", daemon=True)
    _worker.start()
    return True


if __name__ == "__main__":
    main(sys.argv)
