"""
auto_push.py
============

Long-running loop that keeps your data destinations fresh from Schwab so you
never have to re-run an export by hand.

Each cycle pulls READ-ONLY from Schwab (reusing schwab_client) and pushes to:
  - the Next.js app  ->  export_to_app.main()     (writes data/snapshot.json)

Run with:
    python auto_push.py

Stop with Ctrl+C. It is self-contained: it pulls Schwab itself and does NOT
depend on the Streamlit dashboard being open.

.env knobs (all optional):
    APP_PUSH_INTERVAL=60        # seconds between app pushes   (0 = disable)
    AM_POST_OPEN_TIME=09:40     # ET HH:MM — one forced full am_report run after the
                                # open settles (live premiums/greeks/OI). Empty = off.
    AM_POST_OPEN_GRACE_MIN=30   # catch window after that time (so a late start still fires)

Read-only throughout — this never places or cancels an order.
"""

from __future__ import annotations

import json
import os
import time
from datetime import datetime, timezone

from dotenv import load_dotenv

load_dotenv()

# App-driven, write-only re-authentication (dashboard Settings page drops
# requests into reauth_inbox/; this handles them). Optional by design: the
# push loop must keep running even if this module can't be imported.
try:
    import reauth
except Exception as _reauth_exc:  # noqa: BLE001
    reauth = None
    print(f"[auto_push] reauth unavailable: {_reauth_exc}", flush=True)

# App-triggered full trade-history rebuild (P&L "Build trade history" button).
try:
    import backfill
except Exception as _backfill_exc:  # noqa: BLE001
    backfill = None
    print(f"[auto_push] backfill unavailable: {_backfill_exc}", flush=True)

# App-triggered Morning Brief refresh (task_inbox/refresh_report). Optional by
# design — the push loop keeps running even if this module can't be imported.
try:
    import report_refresh
except Exception as _report_refresh_exc:  # noqa: BLE001
    report_refresh = None
    print(f"[auto_push] report_refresh unavailable: {_report_refresh_exc}", flush=True)

# App-triggered quant CSP scan (task_inbox/quant_scan) and its hourly schedule.
try:
    import quant_scan
except Exception as _quant_exc:  # noqa: BLE001
    quant_scan = None
    print(f"[auto_push] quant_scan unavailable: {_quant_exc}", flush=True)

# Next-earnings dates from Yahoo, once a day on a thread of its own (Schwab has none).
# Optional like the rest: without it the Brief's earnings flags use whatever is on file.
try:
    import fetch_earnings
except Exception as _earnings_exc:  # noqa: BLE001
    fetch_earnings = None
    print(f"[auto_push] fetch_earnings unavailable: {_earnings_exc}", flush=True)

try:
    from zoneinfo import ZoneInfo
    _ET = ZoneInfo("America/New_York")
except Exception:
    _ET = None

# Where to write refresh-status.json (the per-feed last/next times the app counts
# down to). Same folder the app reads its data from. None disables status writing.
try:
    from research_sync import _app_data_dir as _resolve_data_dir
    _STATUS_DIR = _resolve_data_dir()
except Exception:
    _STATUS_DIR = None

TICK_SECONDS = 5  # how often the loop wakes to check what's due


def _iso(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, timezone.utc).isoformat(timespec="seconds")


def _write_status(status: dict) -> None:
    """Persist the per-feed last/next refresh times for the app's countdowns. Best
    effort — never let a status-file hiccup disturb the push loop."""
    if not _STATUS_DIR:
        return
    try:
        with open(os.path.join(_STATUS_DIR, "refresh-status.json"), "w", encoding="utf-8") as f:
            json.dump(status, f, indent=2)
    except Exception:
        pass


def _interval(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, default))
    except ValueError:
        return default


def _log(msg: str) -> None:
    print(f"[{datetime.now().strftime('%H:%M:%S')}] {msg}", flush=True)


# Last outcome per target label: (ok: bool, exc: Exception | None). Used to
# keep the re-auth "connected / needs-login" badge honest.
_LAST_RUN: dict = {}


def _looks_auth(exc) -> bool:
    """An AuthError, or anything that reads like a dead token. The app shows a calm
    "Login needed" badge for these instead of a red "failed"."""
    low = (str(exc) or "").lower()
    return (exc.__class__.__name__ == "AuthError" or "invalid_grant" in low or "token" in low
            or "expired" in low or "re-authenticate" in low)


def _run(label: str, fn) -> tuple[float, object]:
    """Run one export. Never raises — a failure in one target must not stop
    the loop or block the other target. Returns (elapsed seconds, fn result)."""
    start = time.time()
    result = None
    try:
        result = fn()
        _LAST_RUN[label] = (True, None)
        _log(f"{label}: ok ({time.time() - start:.1f}s)")
    except SystemExit as exc:
        # Export mains raise SystemExit on config problems (missing env, etc.).
        _LAST_RUN[label] = (False, exc)
        _log(f"{label}: skipped — {exc}")
    except Exception as exc:  # e.g. AuthError when the token needs a refresh
        _LAST_RUN[label] = (False, exc)
        _log(f"{label}: ERROR — {exc}")
    return time.time() - start, result


_ENV_KEY_FOR_LABEL = {
    "app": "APP_PUSH_INTERVAL",
    "history": "HISTORY_PUSH_INTERVAL",
    "research": "RESEARCH_PUSH_INTERVAL",
    "am_report": "AM_REPORT_PUSH_INTERVAL",
    "am_ladder": "AM_LADDER_PUSH_INTERVAL",
    "quant": "QUANT_PUSH_INTERVAL",
    "manual": "MANUAL_PUSH_INTERVAL",
}


def _reload_intervals(targets):
    """Re-read *_PUSH_INTERVAL from .env each tick and apply any change to
    already-running targets, so interval edits from the app's Settings page
    take effect without restarting this process. Only targets enabled at
    startup (interval > 0) are adjusted; flipping a target 0<->nonzero still
    needs a restart. A changed interval takes effect on that target's next
    scheduled run (next_run is intentionally left alone)."""
    load_dotenv(override=True)
    for t in targets:
        env_key = _ENV_KEY_FOR_LABEL.get(t[0])
        if not env_key:
            continue
        new_interval = _interval(env_key, t[2])
        if new_interval > 0 and new_interval != t[2]:
            _log(f"{t[0]}: interval changed {t[2]}s -> {new_interval}s (picked up from .env)")
            t[2] = new_interval


def main() -> None:
    app_interval = _interval("APP_PUSH_INTERVAL", 60)
    history_interval = _interval("HISTORY_PUSH_INTERVAL", 60)
    research_interval = _interval("RESEARCH_PUSH_INTERVAL", 900)
    am_report_interval = _interval("AM_REPORT_PUSH_INTERVAL", 1800)
    am_ladder_interval = _interval("AM_LADDER_PUSH_INTERVAL", 300)
    manual_interval = _interval("MANUAL_PUSH_INTERVAL", app_interval)
    quant_interval = _interval("QUANT_PUSH_INTERVAL", 3600)
    pace_interval = _interval("PACE_PUSH_INTERVAL", 3600)

    # Each target: [label, callable, interval_seconds, next_run_epoch].
    targets: list[list] = []
    if pace_interval > 0:
        # The book against a benchmark bought with the same money on the same days
        # (pace_car.py): one price-history call plus a light cash-flow pull. Hourly.
        import pace_car
        targets.append(["pace", pace_car.main, pace_interval, 0.0])
    if app_interval > 0:
        import export_to_app
        targets.append(["app", export_to_app.main, app_interval, 0.0])
    if manual_interval > 0:
        # Hand-entered positions (other brokers), priced with Schwab market data each
        # cycle into data/manual/snapshot.json — see manual_positions.py. Cheap: two
        # quote calls, and a no-op when nothing has been entered.
        import manual_positions
        targets.append(["manual", manual_positions.main, manual_interval, 0.0])
    if history_interval > 0:
        # Rolling order/txn sync + closed-trade rebuild. Runs a light 2-day pull
        # each tick (deep backfill only on first run or `sync_trade_history.py --full`).
        import sync_trade_history
        targets.append(["history", sync_trade_history.main, history_interval, 0.0])
    if research_interval > 0:
        # Approved-universe indicators (Bollinger/RSI/MACD) + setup flags. Daily
        # indicators only move at the close, so a slow cadence is plenty — the
        # live quote is folded in for an intraday read each run.
        import research_sync
        targets.append(["research", research_sync.main, research_interval, 0.0])
    if am_report_interval > 0:
        # Pre-open market briefing (regime gate + CSP board + VRP + gamma walls),
        # market data only. A 30-min cadence keeps it fresh without hammering chains.
        import am_report
        targets.append(["am_report", am_report.main, am_report_interval, 0.0])
    if am_ladder_interval > 0:
        # Light intraday pass: refresh just the put premiums / VRP on board names
        # (puts-only chains, no candles/trend/gamma). Cheap enough for a few minutes.
        import am_report as _amr
        targets.append(["am_ladder", _amr.refresh_ladders, am_ladder_interval, 0.0])
    if quant_interval > 0 and quant_scan is not None:
        # The wheel study's 4%-target put rule over the approved list (one chain call
        # per name). Hourly during the session; it skips itself when the market is closed.
        targets.append(["quant", quant_scan.main, quant_interval, 0.0])

    if os.environ.get("DESK_FEED", "0").strip() == "1":
        # Same-day SPX prices for the Spread Desk paper book (desk_feed.py). Opt-in, and last
        # in the list so account updates always go first. Idle outside market hours.
        import desk_feed
        targets.append(["desk", desk_feed.main, 60, 0.0])

    if not targets:
        raise SystemExit(
            "Nothing to push. Set at least one *_PUSH_INTERVAL > 0."
        )

    # Daily post-open full run: pin ONE fresh, fully-live board right after the open
    # settles (default 9:40 ET). Premiums, greeks, the VIX family, and OI-based gamma
    # walls are only real once the session is open, so this is the morning board worth
    # reading — independent of where the 30-min am_report interval happens to land.
    # Set AM_POST_OPEN_TIME= (empty) to disable.
    import am_report as _amr_post
    post_open_raw = os.environ.get("AM_POST_OPEN_TIME", "09:40").strip()
    post_open_min: int | None = None
    if post_open_raw and _ET is not None:
        try:
            _ph, _pm = post_open_raw.split(":")
            post_open_min = int(_ph) * 60 + int(_pm)
        except Exception:
            _log(f"AM_POST_OPEN_TIME='{post_open_raw}' invalid — want HH:MM (ET); post-open run off.")
    post_open_grace = _interval("AM_POST_OPEN_GRACE_MIN", 30)
    post_open_fired = None  # date the post-open run last fired

    _log(
        "auto_push started — "
        + ", ".join(f"{t[0]} every {t[2]}s" for t in targets)
        + ". Press Ctrl+C to stop."
    )
    if reauth is not None:
        try:
            reauth.init_status()
        except Exception as exc:  # noqa: BLE001
            _log(f"reauth: init status failed — {exc}")
    status: dict = {}
    earnings_next = time.time() + 120
    try:
        while True:
            now = time.time()
            ran_any = False
            _reload_intervals(targets)

            # Service any write-only re-auth request the app dropped in the inbox.
            if reauth is not None:
                try:
                    reauth.process_inbox()
                except Exception as exc:  # noqa: BLE001
                    _log(f"reauth: inbox error — {exc}")

            # Service an app-triggered full trade-history rebuild (write-only).
            if backfill is not None:
                try:
                    backfill.process(_log)
                except Exception as exc:  # noqa: BLE001
                    _log(f"backfill: error — {exc}")

            # Service an app-triggered Morning Brief rebuild (write-only).
            if report_refresh is not None:
                try:
                    report_refresh.process(_log)
                except Exception as exc:  # noqa: BLE001
                    _log(f"report_refresh: error — {exc}")

            # Service an app-triggered quant scan (write-only).
            if quant_scan is not None:
                try:
                    quant_scan.process(_log)
                except Exception as exc:  # noqa: BLE001
                    _log(f"quant_scan: error — {exc}")

            # Earnings dates: looked at every ten minutes, fetched when the last full
            # lookup is 20 hours old. It starts two minutes in, so the first account
            # pull has written the holdings it reads.
            if fetch_earnings is not None and now >= earnings_next:
                earnings_next = now + 600
                try:
                    if fetch_earnings.daily(_log):
                        _log("earnings: daily lookup started")
                except Exception as exc:  # noqa: BLE001
                    _log(f"earnings: error — {exc}")

            # Daily post-open forced run (e.g. 9:40 ET). Fires once per trading day
            # within the catch window. _run_window() is active only on trading days
            # 9:00–4:10 ET, so it covers weekends/holidays for free.
            if post_open_min is not None:
                try:
                    et = datetime.now(_ET)
                    active, _why = _amr_post._run_window()
                    et_min = et.hour * 60 + et.minute
                    if (active and post_open_min <= et_min < post_open_min + post_open_grace
                            and post_open_fired != et.date()):
                        _run(f"am_report (post-open {post_open_raw} ET)",
                             lambda: _amr_post.main(force=True))
                        post_open_fired = et.date()
                        # Don't let the 30-min interval double-fire right after this.
                        for _t in targets:
                            if _t[0] == "am_report":
                                _t[3] = time.time() + _t[2]
                except Exception as exc:
                    _log(f"post-open: error — {exc}")

            for t in targets:
                label, fn, interval, next_run = t
                if now >= next_run:
                    elapsed, result = _run(label, fn)
                    ran_any = True
                    if label == "app" and reauth is not None:
                        _ok, _exc = _LAST_RUN.get("app", (False, None))
                        try:
                            reauth.note_app_pull(_ok, _exc)
                        except Exception:  # noqa: BLE001
                            pass
                    if elapsed > interval:
                        _log(
                            f"{label}: warning — took {elapsed:.0f}s, longer than its "
                            f"{interval}s interval; this target is slipping behind"
                        )
                    # The ladder refresh picks its own next cadence (tighter on a hot
                    # tape); honor it. Everything else uses its fixed interval.
                    if label == "am_ladder" and isinstance(result, int) and result > 0:
                        used = result
                    else:
                        used = interval
                    t[3] = time.time() + used  # schedule the next run
                    # Every run stamps lastAttemptAt; lastAt moves only when the data did.
                    # A failure carries its message so the app can say "failed 4m ago"
                    # (or "Login needed") instead of quietly looking a bit stale.
                    _ok, _exc = _LAST_RUN.get(label, (True, None))
                    entry = dict(status.get(label) or {})
                    entry.update({"lastAttemptAt": _iso(time.time()), "nextAt": _iso(t[3]), "intervalSec": used})
                    if _ok:
                        entry["lastAt"] = entry["lastAttemptAt"]
                        entry["status"] = "ok"
                        entry.pop("error", None)
                    elif isinstance(_exc, SystemExit):
                        pass  # a deliberate skip (market closed, feed not set up): not a failure, clears nothing
                    else:
                        entry["status"] = "login_required" if _looks_auth(_exc) else "error"
                        entry["error"] = (str(_exc) or _exc.__class__.__name__)[:300]
                    status[label] = entry
            if ran_any:
                _write_status(status)
            time.sleep(TICK_SECONDS)
    except KeyboardInterrupt:
        _log("Stopped.")


if __name__ == "__main__":
    main()
