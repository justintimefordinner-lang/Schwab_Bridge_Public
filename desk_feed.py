"""
desk_feed.py — market data for the Spread Desk (Portfolio Trader's same-day SPX paper book).

Off unless DESK_FEED=1 is in the bridge's .env, so nobody gets it by accident.
Runs once a minute from the open until 20 minutes after the close and writes
APP_DATA_DIR/desk-feed.json. Market data only: no account is read, nothing is ordered.

Schwab calls: one small quote request a minute; at each entry hour (10:00 to 15:00
Eastern) one option chain and one minute-price request; once a day the trading hours
and the daily closes.
"""
from __future__ import annotations

import json
import os
import re
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

OUT_FILE = "desk-feed.json"
LEGS_FILE = "desk-legs.json"        # written by the desk: the option symbols it wants priced each minute
ET = ZoneInfo("America/New_York")
HOURS = range(10, 16)
WINDOW_MIN = 10                     # minutes after the hour in which its chain may be fetched
MAX_LEGS = 40
LEG = re.compile(r"^SPXW\s+\d{6}[PC]\d{8}$")
INDEXES = ("$SPX", "$VIX", "$VIX3M")

_day: dict = {}                     # what has been fetched today; rebuilt after a restart


def enabled() -> bool:
    return os.environ.get("DESK_FEED", "0").strip() == "1"


def session(c, now: datetime) -> tuple[datetime, datetime] | None:
    """Today's (open, close), or None on a closed day. Knows holidays and half days."""
    r = c.get_market_hours([c.MarketHours.Market.EQUITY], date=now.date())
    r.raise_for_status()
    for kind in (r.json().get("equity") or {}).values():
        if kind.get("isOpen"):
            for s in (kind.get("sessionHours") or {}).get("regularMarket") or []:
                return tuple(datetime.fromisoformat(s[k]).astimezone(ET) for k in ("start", "end"))
    return None


def daily_closes(c, now: datetime) -> dict[str, float]:
    """{date: SPX close} for finished days, oldest first."""
    r = c.get_price_history_every_day("$SPX", start_datetime=now - timedelta(days=420), end_datetime=now, need_extended_hours_data=False)
    r.raise_for_status()
    out = {}
    for x in r.json().get("candles") or []:
        d = datetime.fromtimestamp(x["datetime"] / 1000, ET).date()
        if d < now.date() and x.get("close"):
            out[d.isoformat()] = x["close"]
    return dict(sorted(out.items()))


def minute_prices(c, start: datetime, now: datetime) -> list[list]:
    """[[minute the bar ended, close], ...] since the open. The bar still forming is left out."""
    r = c.get_price_history_every_minute("$SPX", start_datetime=start, end_datetime=now, need_extended_hours_data=False)
    r.raise_for_status()
    out = []
    for x in r.json().get("candles") or []:
        end = datetime.fromtimestamp(x["datetime"] / 1000, ET) + timedelta(minutes=1)
        if start < end <= now and x.get("close"):
            out.append([end.hour * 60 + end.minute, x["close"]])
    return sorted(out)


def chain(c, now: datetime) -> dict:
    """{"put": {strike: [bid, ask, symbol]}, "call": ...} for SPXW options expiring today."""
    r = c.get_option_chain("$SPX", contract_type=c.Options.ContractType.ALL, strike_count=160, from_date=now.date(), to_date=now.date())
    r.raise_for_status()
    d, out = r.json(), {"put": {}, "call": {}}
    if d.get("isDelayed"):
        raise RuntimeError("option prices are delayed")
    for side in out:
        for strikes in (d.get(side + "ExpDateMap") or {}).values():
            for rows in strikes.values():
                for o in rows:
                    if LEG.match(str(o.get("symbol", ""))) and o.get("ask"):
                        out[side][f"{o['strikePrice']:g}"] = [o.get("bid") or 0, o["ask"], o["symbol"]]
    return out


def _wanted(data_dir: str) -> list[str]:
    try:
        with open(os.path.join(data_dir, LEGS_FILE), encoding="utf-8") as f:
            return [s for s in json.load(f).get("symbols", []) if isinstance(s, str) and LEG.match(s)][:MAX_LEGS]
    except (OSError, ValueError, AttributeError):
        return []


def step(c, now: datetime, data_dir: str) -> dict | None:
    """One pass. Returns what was written, or None when there was nothing to do."""
    today = now.date().isoformat()
    mins = now.hour * 60 + now.minute
    if now.weekday() >= 5 or not 565 <= mins < 985:
        return None
    if _day.get("date") != today:
        hours = session(c, now)
        _day.clear()
        _day.update(date=today, hours=hours, closes=None, chain=None, minutes=None, samples=[], final=None)
    if not _day["hours"]:
        return None
    start, end = _day["hours"]
    if not start <= now < end + timedelta(minutes=20) or (_day["final"] and now >= end + timedelta(minutes=10)):
        return None

    errors = []
    r = c.get_quotes([*INDEXES, *_wanted(data_dir)])
    r.raise_for_status()
    quotes = {k: (v or {}).get("quote") or {} for k, v in (r.json() or {}).items()}
    spx = quotes.get("$SPX") or {}
    if now < end and spx.get("lastPrice"):
        _day["samples"].append([mins, spx["lastPrice"]])
    if _day["closes"] is None:
        try:
            _day["closes"] = daily_closes(c, now)
        except Exception as exc:  # noqa: BLE001 — tried again next minute; the desk does not trade without it
            errors.append(f"daily closes: {exc}")
    if now.hour in HOURS and now.minute < WINDOW_MIN and now < end and (_day["chain"] or {}).get("hour") != now.hour:
        try:
            got = chain(c, now)
            if got["put"] and got["call"]:
                _day["chain"] = {"hour": now.hour, "at": now.isoformat(timespec="seconds"), **got}
        except Exception as exc:  # noqa: BLE001
            errors.append(f"options: {exc}")
        try:
            _day["minutes"] = {"hour": now.hour, "bars": minute_prices(c, start, now)}
        except Exception as exc:  # noqa: BLE001 — the desk falls back on the once-a-minute samples
            errors.append(f"minute prices: {exc}")
    if now >= end + timedelta(minutes=5) and spx.get("lastPrice") and not _day["final"]:
        _day["final"] = {"date": today, "close": spx["lastPrice"]}

    out = {
        "asOf": now.isoformat(timespec="seconds"), "date": today, "open": start.isoformat(), "close": end.isoformat(),
        "index": {k[1:]: {"last": quotes.get(k, {}).get("lastPrice"), "prevClose": quotes.get(k, {}).get("closePrice"),
                          "time": quotes.get(k, {}).get("tradeTime") or quotes.get(k, {}).get("quoteTime")} for k in INDEXES},
        "legs": {k: [q.get("bidPrice") or 0, q["askPrice"]] for k, q in quotes.items() if k not in INDEXES and q.get("askPrice")},
        "closes": _day["closes"] or {}, "chain": _day["chain"], "minutes": _day["minutes"], "samples": _day["samples"],
        "final": _day["final"], "errors": [str(e)[:160] for e in errors],
    }
    path = os.path.join(data_dir, OUT_FILE)
    with open(path + ".tmp", "w", encoding="utf-8") as f:
        json.dump(out, f)
    os.replace(path + ".tmp", path)
    return out


def main() -> None:
    now = datetime.now(ET)
    if now.weekday() >= 5 or not 565 <= now.hour * 60 + now.minute < 985:
        return
    import schwab_client as sc
    from research_sync import _app_data_dir

    step(sc.get_client(), now, _app_data_dir())
