"""
hedge_desk.py — market data for the dashboard's Hedge Desk page.

The Hedge Desk reads a standing index-put program against the account: a dial
set from VXN, VIX, the VIX futures curve and the drawdown, and for each setting
a standard hedge with a price above which the round is skipped. The dashboard
does all of that itself. What it cannot get on its own is what this module
writes to APP_DATA_DIR/hedge-desk.json:

  * chains  — the put side of QQQ and SMH, thinned to the expirations and
              strikes the playbook's shapes use (a 1-2 week floor put 3-5%
              below; put spreads 6-10 weeks out; far puts 2-3 months out,
              down to 20% below the market);
  * vx      — this month's and next month's VIX futures, for the curve;
  * vol     — how far $VIX and $VXN have moved today (nothing is bought on a
              day either is up more than 15%).

Every part is independent: a chain that will not load, or futures Schwab does
not quote, is simply left out and the dashboard falls back (prices only, and
VIX against 3-month VIX for the curve).

Called from quant_scan.scan() on the hourly scan, inside a try/except, so it
can never sink the scan. Also runs on its own:  python hedge_desk.py

Read-only. Four chain calls and two quote calls.
"""
from __future__ import annotations

import json
import os
import time
from datetime import date, datetime, timedelta, timezone

OUT_FILE = "hedge-desk.json"
SYMS = ("QQQ", "SMH")
PAUSE_SEC = 0.5

# One chain call per window:
#   (first day out, last day out, strikes around the money to ask for,
#    lowest strike kept as a share of spot, highest, days out the shapes sit at)
WINDOWS = (
    (4, 17, 90, 0.93, 0.99, (10,)),          # the Crisis floor put
    (38, 98, 320, 0.78, 1.00, (49, 56, 76)),  # put spreads, crisis spreads, far puts
)
EXPIRIES_PER_TARGET = 2   # expirations kept either side of each target
COARSE_ABOVE = 200.0      # past this price, the far window keeps $5 strikes only

MONTH_CODES = "FGHJKMNQUVXZ"


def _fetch_puts(c, sym: str, first: int, last: int, strike_count: int) -> dict | None:
    """Raw Schwab put chain for expirations `first`..`last` days out, or None."""
    try:
        resp = c.get_option_chain(
            sym,
            contract_type=c.Options.ContractType.PUT,
            strike_count=strike_count,
            from_date=date.today() + timedelta(days=first),
            to_date=date.today() + timedelta(days=last),
            include_underlying_quote=True,
        )
        resp.raise_for_status()
    except Exception:  # noqa: BLE001
        return None
    data = resp.json() or {}
    return data if data.get("putExpDateMap") else None


def _prev_close(chain: dict) -> float | None:
    """The fund's previous close, from the quote Schwab sends with the chain. The trader reads
    a "new low" off closes, not off prices touched during the day."""
    try:
        v = float((chain.get("underlying") or {}).get("close") or 0)
    except (TypeError, ValueError):
        return None
    return round(v, 2) if v > 0 else None


def _spot_of(chain: dict) -> float | None:
    spot = chain.get("underlyingPrice") or (chain.get("underlying") or {}).get("last")
    try:
        spot = float(spot) if spot else None
    except (TypeError, ValueError):
        spot = None
    return spot if spot and spot > 0 else None


def _rows(chain: dict, spot: float, lo: float, hi: float, targets: tuple, coarse: bool, today: date) -> list[dict]:
    """The chain's puts inside the strike band, for the expirations nearest each target."""
    by_exp: dict[str, tuple[int, dict]] = {}
    for exp_key, strikes in (chain.get("putExpDateMap") or {}).items():
        exp = str(exp_key).split(":")[0]
        try:
            dte = (date.fromisoformat(exp) - today).days
        except ValueError:
            continue
        if isinstance(strikes, dict):
            by_exp[exp] = (dte, strikes)

    keep: set[str] = set()
    for target in targets:
        nearest = sorted(by_exp, key=lambda e: abs(by_exp[e][0] - target))
        keep.update(nearest[:EXPIRIES_PER_TARGET])

    out: list[dict] = []
    for exp in sorted(keep):
        dte, strikes = by_exp[exp]
        for strike_s, lst in strikes.items():
            cdata = lst[0] if isinstance(lst, list) and lst else None
            if not isinstance(cdata, dict):
                continue
            try:
                strike = float(strike_s)
                ask = float(cdata.get("ask") or 0.0)
                bid = float(cdata.get("bid") or 0.0)
            except (TypeError, ValueError):
                continue
            if ask <= 0 or not (lo * spot <= strike <= hi * spot):
                continue
            if coarse and abs(strike / 5.0 - round(strike / 5.0)) > 1e-6:
                continue
            out.append({"exp": exp, "dte": dte, "strike": round(strike, 2), "bid": round(bid, 2), "ask": round(ask, 2)})
    return out


def put_chain(c, sym: str) -> dict | None:
    """{"sym", "price", "prevClose", "puts": [...]} for one fund, or None when nothing loaded."""
    today = date.today()
    spot = None
    prev = None
    puts: list[dict] = []
    for n, (first, last, count, lo, hi, targets) in enumerate(WINDOWS):
        chain = _fetch_puts(c, sym, first, last, count)
        time.sleep(PAUSE_SEC)
        if not chain:
            continue
        s = _spot_of(chain)
        if not s:
            continue
        spot = s
        prev = _prev_close(chain) or prev
        coarse = n > 0 and s >= COARSE_ABOVE
        puts.extend(_rows(chain, s, lo, hi, targets, coarse, today))
    if not spot or not puts:
        return None
    puts.sort(key=lambda p: (p["dte"], p["strike"]))
    return {"sym": sym, "price": round(spot, 2), "prevClose": prev, "puts": puts}


def _third_friday(year: int, month: int) -> date:
    first = date(year, month, 1)
    first_friday = first + timedelta(days=(4 - first.weekday()) % 7)
    return first_friday + timedelta(days=14)


def _next_month(year: int, month: int) -> tuple[int, int]:
    return (year + 1, 1) if month == 12 else (year, month + 1)


def vx_contracts(today: date, n: int = 2) -> list[tuple[str, date]]:
    """The next `n` VIX futures as (Schwab symbol, settlement date). A month's
    contract settles on the Wednesday 30 days before the third Friday of the
    month after it."""
    out: list[tuple[str, date]] = []
    year, month = today.year, today.month
    while len(out) < n:
        ny, nm = _next_month(year, month)
        settles = _third_friday(ny, nm) - timedelta(days=30)
        if settles > today:
            out.append((f"/VX{MONTH_CODES[month - 1]}{year % 100:02d}", settles))
        year, month = ny, nm
    return out


def vx_curve(c) -> dict | None:
    """{"front": {...}, "next": {...}} from the two nearest VIX futures, or None."""
    import schwab_client as sc

    wanted = vx_contracts(date.today(), 2)
    quotes = sc.get_quotes_raw(c, [sym for sym, _ in wanted])
    legs = []
    for sym, settles in wanted:
        price = sc.quote_price(quotes.get(sym) or {}, ("mark", "lastPrice", "closePrice"))
        # A VIX future outside this range is a bad quote, not a market.
        if price is None or not (5.0 < float(price) < 150.0):
            return None
        legs.append({"sym": sym, "price": round(float(price), 2), "exp": settles.isoformat()})
    return {"front": legs[0], "next": legs[1]}


def vol_moves(c) -> dict | None:
    """Today's percent move in $VIX and $VXN, where Schwab quotes them."""
    import schwab_client as sc

    quotes = sc.get_quotes_raw(c, ["$VIX", "$VXN"])
    out: dict[str, float] = {}
    for sym, key in (("$VIX", "vixChgPct"), ("$VXN", "vxnChgPct")):
        q = quotes.get(sym) or {}
        last = sc.quote_price(q, ("lastPrice", "mark"))
        close = q.get("closePrice")
        try:
            if last is not None and close and float(close) > 0:
                out[key] = round((float(last) / float(close) - 1.0) * 100.0, 2)
        except (TypeError, ValueError):
            continue
    return out or None


def write(c, data_dir: str) -> dict:
    """Build the payload and write APP_DATA_DIR/hedge-desk.json."""
    chains: dict[str, dict | None] = {}
    for sym in SYMS:
        try:
            chains[sym] = put_chain(c, sym)
        except Exception as exc:  # noqa: BLE001 — one fund must not cost the other
            print(f"hedge desk: {sym} chain failed ({exc})")
            chains[sym] = None
    try:
        vx = vx_curve(c)
    except Exception as exc:  # noqa: BLE001
        print(f"hedge desk: VIX futures unavailable ({exc})")
        vx = None
    try:
        vol = vol_moves(c)
    except Exception as exc:  # noqa: BLE001
        print(f"hedge desk: vol moves unavailable ({exc})")
        vol = None

    payload = {
        "meta": {"asOf": datetime.now(timezone.utc).isoformat(timespec="seconds"), "source": "schwab-bridge"},
        "chains": chains,
        "vx": vx,
        "vol": vol,
    }
    out_path = os.path.join(data_dir, OUT_FILE)
    tmp = out_path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(payload, f)
    os.replace(tmp, out_path)
    loaded = ", ".join(f"{s} {len((chains[s] or {}).get('puts', []))} puts" for s in SYMS)
    print(f"hedge desk: {loaded}; VIX futures {'quoted' if vx else 'not quoted'}")
    return payload


def main() -> None:
    import quant_scan
    import schwab_client as sc

    write(sc.get_client(), quant_scan._data_dir())


if __name__ == "__main__":
    main()
