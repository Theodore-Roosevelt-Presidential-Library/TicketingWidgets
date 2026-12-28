#!/usr/bin/env python3
"""
Fetch General Admission availability-by-time-slot from the ACME Reporting API,
compute sold-out status and sell-out risk, and publish:

  data/availability.json   consumed by the public widgets
  data/history.json        rolling 72h of 15-min snapshots (intraday pace)
  data/leads.json          pct-sold observed at each days-out lead time
  data/archive/YYYY-MM.json permanent per-day outcomes (grows forever -> YoY)
  data/analytics.json      day-of-week sell-out behavior over the lookback window
  data/stats.json          year-to-date sold + checked-in counts for the monitor
  data/hourly.json         tickets + check-ins by entry hour, per day (monitor heatmap)

The availability report ("TRPL: 2026 Availability", definition
69c18975669b758620b4c586) is used only as an async-job handle: we send our own
queryExpression (availability_query_expression) so back-office edits to that
saved report cannot change what the widgets publish. It returns one row per GA
event INSTANCE with EventStartTime, EventId, AvailableQuantity, and Capacity.
Each run requests (today - lookbackDays) -> (today + daysAhead): past days
bootstrap the archive with final outcomes, future days feed the widgets and
lead curves.

SUPPLY IS NARROWER THAN DEMAND. The widget may only show what a visitor can
buy online (AVAILABILITY_EVENT_NAMES = "General Admission"); the monitor must
count every ticket sold, including the door (SALES_EVENT_NAMES adds Flex
Tickets and Walk-Up). Keep those two lists separate.

Filtering on EventName alone is not sufficient. Staff holds built off the GA
template inherit the name "General Admission" and pass the filter even though
they were never put on sale online -- on 2026-09-07 three such instances (62
admissions each, 1:15/1:30/1:45 PM) showed as available in the widget while the
checkout had them sold out. The Events collection exposes no sales-channel or
visibility field to filter on, so those instances are listed by id in
config.excludeEventIds. Grouping by EventId (rather than the saved report's
group-by-start-time) is what makes them separable at all.

TWO REPORTS, TWO JOBS -- do not mix them up:

  Events collection (availability)   -> supply. Slot capacity and what is left.
                                        Drives sell-out risk and the widgets.
  TicketAnalytics collection (sales) -> demand. TicketQuantity is the actual
                                        count of tickets on orders, and
                                        CheckedInCount is real scan data.

Sold counts MUST come from TicketAnalytics. Inferring sold as
(Capacity - AvailableQuantity) undercounts badly: it excludes event types that
are not General Admission (Flex Tickets, Walk-Up), and it silently floors at
capacity on days that sell past it. Measured against ACME for 2026-07-04 ->
2026-09-04, that inference was 12,765 tickets light on 115,052 -- a 6.7% GA
undercount that swung between 1.4% and 21.8% day to day, so it cannot be
corrected with a fixed factor. The capacity-derived numbers are still kept in
stats.json under "inventory" because the risk model uses them, but nothing
user-facing should report them as tickets sold.

Why day-of-week analytics: percent-sold alone is misleading. A day can sit at
60% sold the night before and still sell out by mid-morning from walk-up
demand. Risk is therefore driven by observed same-day demand for that weekday
(and per-slot sell-out history), not just current supply.

ACME Reporting API flow (see
https://developers.acmeticketing.com/support/solutions/articles/33000275437):
  1. GET  /v2/b2b/analytics/report/definitions/{id}
  2. POST /v2/b2b/async/report   {reportUuid, queryExpression, dateRangeField,
                                  startDate, endDate}
  3. GET  /v2/b2b/async/report/{id}        poll until Completed
  4. GET  /v2/b2b/async/report/json/{id}   columnar results

Environment variables (a gitignored .env at the repo root is loaded first):
  ACME_API_KEY           required for live mode (GitHub Actions secret)
  ACME_API_BASE          default https://api.acmeticketing.com
  ACME_REPORT_ID         availability report, default 69c18975669b758620b4c586
  ACME_SALES_REPORT_ID   sales report handle, default 6a9acc9efdf8e0b5bcb2fb12
  ACME_SALES_EVENT_NAMES default "General Admission,Flex Tickets,Walk-Up"
  ACME_AVAILABILITY_EVENT_NAMES default "General Admission" (online-sellable only)
  ACME_ORIGIN_REPORT_ID  Transactions report handle for visitor origin
  ACME_FORCE_ORIGIN      set to "1" to refresh origin.json regardless of its age
  ACME_FORCE_HOURLY      set to "1" to refresh hourly.json regardless of its age
  MOCK                   set to "1" to force sample data (no API call)

Runs on Python 3.9+ stdlib only.
"""

import calendar
import collections
import json
import os
import random
import statistics
import sys
import time
import urllib.request
import urllib.error
from datetime import datetime, timedelta, date
from pathlib import Path
from zoneinfo import ZoneInfo

import site_hours

ROOT = Path(__file__).resolve().parent.parent

# Load .env for local testing (gitignored). Real env vars take precedence.
_env_file = ROOT / ".env"
if _env_file.exists():
    for _line in _env_file.read_text().splitlines():
        _line = _line.strip()
        if _line and not _line.startswith("#") and "=" in _line:
            _k, _v = _line.split("=", 1)
            os.environ.setdefault(_k.strip(), _v.strip())

DATA_DIR = ROOT / "data"
ARCHIVE_DIR = DATA_DIR / "archive"
CONFIG_PATH = ROOT / "config.json"
HISTORY_PATH = DATA_DIR / "history.json"
LEADS_PATH = DATA_DIR / "leads.json"
ANALYTICS_PATH = DATA_DIR / "analytics.json"
OUTPUT_PATH = DATA_DIR / "availability.json"
STATS_PATH = DATA_DIR / "stats.json"
ORIGIN_PATH = DATA_DIR / "origin.json"
RAW_PATH = DATA_DIR / "raw-report.json"  # last raw API response, for debugging
RAW_SALES_PATH = DATA_DIR / "raw-sales.json"

def env_str(name, default):
    """Environment override that treats blank as absent.

    GitHub Actions renders an unset workflow_dispatch input as an EMPTY STRING,
    not as nothing — so on a `schedule` run the variable is present but blank.
    os.environ.get(name, default) only falls back when the key is MISSING, so a
    blank would otherwise win over the default and break the caller. This cost
    us every overnight run of fill_customer_state.py.
    """
    v = os.environ.get(name)
    return default if v is None or not str(v).strip() else str(v).strip()


def env_int(name, default):
    try:
        return int(env_str(name, default))
    except (TypeError, ValueError):
        print(f"WARNING: {name}={os.environ.get(name)!r} is not an integer; "
              f"using {default}", file=sys.stderr)
        return int(default)


API_BASE = env_str("ACME_API_BASE", "https://api.acmeticketing.com").rstrip("/")
API_KEY = env_str("ACME_API_KEY", "")
if API_KEY == "paste-key-here":
    API_KEY = ""
REPORT_ID = env_str("ACME_REPORT_ID", "69c18975669b758620b4c586")
# Any existing TicketAnalytics report uuid works as the async-job handle; we
# always send our own queryExpression below, so edits to that saved report in
# the ACME back office cannot move these numbers.
SALES_REPORT_ID = env_str("ACME_SALES_REPORT_ID", "6a9acc9efdf8e0b5bcb2fb12")
# Visitor origin comes from the Transactions collection (the only one carrying a
# customer address). As with the sales report, this uuid is just an async-job
# handle -- any Transactions report works, because we always send our own
# queryExpression. Set ACME_ORIGIN_REPORT_ID if this one is ever deleted.
ORIGIN_REPORT_ID = env_str("ACME_ORIGIN_REPORT_ID", "69e2b83a6f2620bbaeb5062e")
SALES_EVENT_NAMES = os.environ.get(
    "ACME_SALES_EVENT_NAMES", "General Admission,Flex Tickets,Walk-Up")
# Supply-side (widget) filter. Deliberately NARROWER than SALES_EVENT_NAMES:
# the widget may only advertise what a visitor can actually buy online, while
# the monitor must still count every ticket sold. Flex Tickets and Walk-Up are
# sold at the door, so they are supply we must not offer -- but they are demand
# we must still report. Do not "unify" these two lists.
AVAILABILITY_EVENT_NAMES = env_str(
    "ACME_AVAILABILITY_EVENT_NAMES", "General Admission")
MOCK = os.environ.get("MOCK", "") == "1" or not API_KEY

POLL_INTERVAL_S = 5
POLL_TIMEOUT_S = 300
HISTORY_KEEP_HOURS = 72


# ---------------------------------------------------------------- API helpers

def api_request(method, path, payload=None):
    url = f"{API_BASE}{path}"
    headers = {
        "x-acme-api-key": API_KEY,
        "Accept": "application/json",
        "User-Agent": "TRPL-TicketingWidgets/1.0 (github.com/Theodore-Roosevelt-Presidential-Library/TicketingWidgets)",
    }
    data = None
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    for attempt in range(3):
        try:
            with urllib.request.urlopen(req, timeout=60) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            body = e.read().decode("utf-8", "replace")[:500]
            if e.code == 429 and attempt < 2:
                print("429 rate limited; retrying in 30s ...", file=sys.stderr)
                time.sleep(30)
                continue
            raise RuntimeError(f"{method} {path} -> HTTP {e.code}: {body}") from e
        except urllib.error.URLError:
            if attempt < 2:
                time.sleep(10)
                continue
            raise


def execute_report(report_uuid, query_expression, date_field, start, end):
    """POST an async report, poll to completion, return the columnar JSON."""
    payload = {
        "reportUuid": report_uuid,
        "queryExpression": query_expression,
        "dateRangeField": date_field,
        "startDate": start.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "endDate": end.strftime("%Y-%m-%dT%H:%M:%S%z"),
    }

    print(f"Executing report for {payload['startDate']} -> {payload['endDate']} ...")
    instance = api_request("POST", "/v2/b2b/async/report", payload)
    instance_id = instance.get("id")
    if not instance_id:
        raise RuntimeError(f"No report instance id in response: {instance}")

    print(f"Polling report instance {instance_id} ...")
    deadline = time.time() + POLL_TIMEOUT_S
    while time.time() < deadline:
        status_obj = api_request("GET", f"/v2/b2b/async/report/{instance_id}")
        status = str(status_obj.get("status", "")).lower()
        if status in ("complete", "completed", "success"):
            break
        if status in ("failed", "error", "cancelled"):
            raise RuntimeError(f"Report failed: {status_obj}")
        time.sleep(POLL_INTERVAL_S)
    else:
        raise RuntimeError("Timed out waiting for report to complete")

    print("Retrieving results ...")
    return api_request("GET", f"/v2/b2b/async/report/json/{instance_id}")


def availability_query_expression():
    """Events: one row per event INSTANCE, not per start time.

    The saved report ("TRPL: 2026 Availability") groups by EventStartTime with
    groupFunction "Date", which sums every instance sharing a start time into a
    single row. That hid a real defect: staff holds built off the GA template
    are named "General Admission", pass the report's name filter, and get added
    straight into the public numbers -- so a slot that is sold out on the
    checkout was showing 62 admissions free in the widget.

    Grouping by EventId instead keeps the instances separate so
    config.excludeEventIds can drop the ones that were never on sale online,
    and parse_availability sums whatever survives. We send this expression
    ourselves rather than reading it off the definition, so back-office edits
    to that saved report cannot silently change what the widgets publish (same
    reasoning as SALES_REPORT_ID above).
    """
    return {
        "collectionName": "Events",
        "findQueries": [{
            "fieldName": "EventName",
            "fieldValue": AVAILABILITY_EVENT_NAMES,
            "operator": "equals",
        }],
        "findFields": [
            {"fieldName": "EventStartTime", "include": True},
            {"fieldName": "EventId", "include": True},
            {"fieldName": "AvailableQuantity", "include": True},
            {"fieldName": "Capacity", "include": True},
        ],
        "sortFields": [],
        "groupFields": [
            {"fieldName": "EventStartTime", "groupFunction": None},
            {"fieldName": "EventId", "groupFunction": None},
        ],
        "summaryFields": [
            {"fieldName": "AvailableQuantity", "summaryFunction": "Sum"},
            {"fieldName": "Capacity", "summaryFunction": "Sum"},
        ],
        "countFields": [],
        "limit": 0,
    }


def run_report(tz, horizon_days, lookback_days):
    """Availability: execute for (today - lookback) -> (today + horizon)."""
    now = datetime.now(tz)
    start = (now - timedelta(days=lookback_days)).replace(hour=0, minute=0, second=0, microsecond=0)
    end = (now + timedelta(days=horizon_days)).replace(hour=23, minute=59, second=59, microsecond=0)
    return execute_report(REPORT_ID, availability_query_expression(),
                          "EventStartTime", start, end)


# ------------------------------------------------------------- sales report

def sales_query_expression():
    """TicketAnalytics: actual tickets on orders, by arrival date and event.

    Grouped DayMonthYear (a real calendar date). ACME's "Day" group function
    returns day-of-month 1-31, which collapses Jul 8 / Aug 8 / Sep 8 into one
    row -- correct totals, but impossible to reconcile day by day.
    """
    return {
        "collectionName": "TicketAnalytics",
        "findQueries": [{
            "fieldName": "EventName",
            "fieldValue": SALES_EVENT_NAMES,
            "operator": "contains",
        }],
        "findFields": [
            {"fieldName": "EventStartTime", "include": True},
            {"fieldName": "EventName", "include": True},
            {"fieldName": "TicketQuantity", "include": True},
            {"fieldName": "CheckedInCount", "include": True},
        ],
        "sortFields": [],
        "groupFields": [
            {"fieldName": "EventStartTime", "groupFunction": "DayMonthYear"},
            {"fieldName": "EventName", "groupFunction": None},
        ],
        "summaryFields": [
            {"fieldName": "TicketQuantity", "summaryFunction": "Sum"},
            {"fieldName": "CheckedInCount", "summaryFunction": "Sum"},
        ],
        "countFields": [],
        "limit": 0,
    }


def run_sales_report(tz, year):
    """Execute the sales report across the whole calendar year."""
    start = datetime(int(year), 1, 1, 0, 0, 0, tzinfo=tz)
    end = datetime(int(year), 12, 31, 23, 59, 59, tzinfo=tz)
    return execute_report(SALES_REPORT_ID, sales_query_expression(),
                          "EventStartTime", start, end)


def parse_sales(raw, today_iso):
    """Fold the columnar sales result into totals by event name and by date."""
    field_list = raw.get("resultFieldList") if isinstance(raw, dict) else None
    if not field_list:
        raise RuntimeError(f"Unexpected sales result shape: {type(raw)}")
    cols = {str(f.get("fieldName", "")): (f.get("values") or []) for f in field_list}
    dates = cols.get("EventStartTime")
    names = cols.get("EventName")
    qty = cols.get("TicketQuantity")
    checked = cols.get("CheckedInCount")
    if not dates or names is None or qty is None:
        raise RuntimeError(f"Sales report missing columns. Found: {list(cols)}")

    def num(seq, i):
        try:
            return int(float(seq[i]))
        except (IndexError, TypeError, ValueError):
            return 0

    by_name, by_date = {}, {}
    for i, d in enumerate(dates):
        d = str(d)[:10]
        if len(d) != 10 or d[4] != "-":
            continue  # guard against a group-function change upstream
        name = str(names[i]) if i < len(names) else "Unknown"
        q = num(qty, i)
        c = num(checked, i) if checked else 0
        rec = by_name.setdefault(name, {"sold": 0, "arrivedToDate": 0,
                                        "futureArrivals": 0, "checkedIn": 0,
                                        "checkedInToDate": 0})
        rec["sold"] += q
        rec["checkedIn"] += c
        # Scans can land against a future-dated event (an early Flex redemption,
        # say). Keep those out of the attendance figure so it stays comparable
        # to a "PE: GA Tickets Checked In" run ending today.
        if d <= today_iso:
            rec["arrivedToDate"] += q
            rec["checkedInToDate"] += c
        else:
            rec["futureArrivals"] += q
        day = by_date.setdefault(d, {"sold": 0, "checkedIn": 0})
        day["sold"] += q
        day["checkedIn"] += c

    total = {k: sum(r[k] for r in by_name.values())
             for k in ("sold", "arrivedToDate", "futureArrivals",
                       "checkedIn", "checkedInToDate")}
    today = by_date.get(today_iso, {"sold": 0, "checkedIn": 0})
    return {
        "total": total,
        "today": today,
        "byEventName": dict(sorted(by_name.items(), key=lambda kv: -kv[1]["sold"])),
        "byDate": dict(sorted(by_date.items())),
    }



# ------------------------------------------------------- hourly attendance

HOURLY_PATH = DATA_DIR / "hourly.json"
# Bump when the shape of hourly.json changes so the age gate refreshes at once.
HOURLY_SCHEMA = 1


def hourly_query_expression():
    """TicketAnalytics by entry time: tickets and scans per event instance.

    Same collection, filter and measures as sales_query_expression, but
    EventStartTime is grouped with no function so each timed-entry slot keeps
    its own clock time instead of collapsing to a date. That is the dimension
    the monitor's hour-by-weekday heatmap needs. CheckedInCount is attributed
    to the ticket's entry slot (ACME does not expose the scan clock time
    here), so this measures arrivals by entry time, not door-scan time.
    """
    q = sales_query_expression()
    q["groupFields"] = [
        {"fieldName": "EventStartTime", "groupFunction": None},
        {"fieldName": "EventName", "groupFunction": None},
    ]
    return q


def hourly_due(tz, refresh_hours):
    """Same age gate as origin: patterns move by the week, not the minute."""
    if os.environ.get("ACME_FORCE_HOURLY") == "1":
        return True, "forced by ACME_FORCE_HOURLY"
    prev = load_json(HOURLY_PATH, None)
    if not prev:
        return True, "no hourly.json yet"
    if prev.get("schema") != HOURLY_SCHEMA:
        return True, f"schema {prev.get('schema')} -> {HOURLY_SCHEMA}"
    try:
        age = (datetime.now(tz) - datetime.fromisoformat(prev["generatedAt"])).total_seconds() / 3600
    except (KeyError, TypeError, ValueError):
        return True, "hourly.json unreadable"
    if age >= max(0.0, refresh_hours - 0.25):
        return True, f"last refreshed {age:.1f}h ago"
    return False, f"last refreshed {age:.1f}h ago"


def compute_hourly(raw, tz, season_start, today_iso, closed_dates=None):
    """Fold the per-instance result into {date: {hour: [sold, checkedIn]}}.

    Completed days only (today is still filling in). Hours are Mountain Time
    and bucket every slot by its starting hour, so 1:00/1:15/1:30/1:45 all
    land in 1 PM.

    Some event types may not be timed at all -- e.g. a Flex ticket built as one
    all-day instance per date. Piling those onto the opening hour would invent
    a morning rush, so any event name that only ever has a single start time
    per date (across a meaningful number of dates) is reported separately as
    untimed and left out of the hourly cells.
    """
    closed_dates = closed_dates or {}
    field_list = raw.get("resultFieldList") if isinstance(raw, dict) else None
    if not field_list:
        raise RuntimeError(f"Unexpected hourly result shape: {type(raw)}")
    cols = {str(f.get("fieldName", "")): (f.get("values") or []) for f in field_list}
    times = cols.get("EventStartTime")
    names = cols.get("EventName") or []
    qty = cols.get("TicketQuantity") or []
    checked = cols.get("CheckedInCount") or []
    if not times:
        raise RuntimeError(f"Hourly report missing EventStartTime. Found: {list(cols)}")

    def num(seq, i):
        try:
            return int(float(seq[i]))
        except (IndexError, TypeError, ValueError):
            return 0

    rows = []
    unparsed = 0
    for i, t in enumerate(times):
        ts = str(t)
        if len(ts) <= 10:  # date only: the group function did not keep the time
            unparsed += 1
            continue
        try:
            dt = datetime.fromisoformat(ts.replace("Z", "+00:00"))
        except ValueError:
            unparsed += 1
            continue
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=ZoneInfo("UTC"))
        dt = dt.astimezone(tz)
        d = dt.date().isoformat()
        if d < season_start or d >= today_iso or d in closed_dates:
            continue
        name = str(names[i]) if i < len(names) else "Unknown"
        rows.append((d, dt.hour, dt.strftime("%H:%M"), name, num(qty, i), num(checked, i)))
    if not rows and unparsed:
        raise RuntimeError(
            f"Hourly report returned {unparsed} rows with no clock time; ACME may have "
            "applied a date group function. Not publishing hourly.json.")

    # Which event names are timed? Distinct start times per date, per name.
    per_name = collections.defaultdict(lambda: collections.defaultdict(set))
    for d, _h, hm, name, q, _c in rows:
        if q:
            per_name[name][d].add(hm)
    untimed = {}
    for name, by_date in per_name.items():
        counts = [len(v) for v in by_date.values()]
        if len(counts) >= 5 and statistics.median(counts) <= 1:
            untimed[name] = {"tickets": 0, "checkedIn": 0, "dates": len(counts),
                             "startTimes": sorted({hm for v in by_date.values() for hm in v})[:5]}

    days = {}
    by_name = collections.defaultdict(lambda: {"tickets": 0, "checkedIn": 0})
    for d, h, _hm, name, q, c in rows:
        if name in untimed:
            untimed[name]["tickets"] += q
            untimed[name]["checkedIn"] += c
            continue
        by_name[name]["tickets"] += q
        by_name[name]["checkedIn"] += c
        cell = days.setdefault(d, {}).setdefault(str(h), [0, 0])
        cell[0] += q
        cell[1] += c
    # Drop dates with nothing timed on them (no-sale days would read as zeros).
    days = {d: v for d, v in sorted(days.items()) if sum(x[0] for x in v.values()) > 0}

    return {
        "schema": HOURLY_SCHEMA,
        "generatedAt": datetime.now(tz).isoformat(),
        "timezone": str(tz),
        "source": "ACME TicketAnalytics grouped by EventStartTime (entry slot) and EventName. "
                  "Cells are [ticketsSold, checkedIn] per Mountain-Time hour; checked-in is "
                  "attributed to the ticket's entry slot, not the scan clock time.",
        "eventNames": SALES_EVENT_NAMES.split(","),
        "timedEvents": dict(sorted(by_name.items(), key=lambda kv: -kv[1]["tickets"])),
        "untimedEvents": untimed,
        "firstDay": next(iter(days), None),
        "lastDay": next(reversed(days), None) if days else None,
        "days": days,
    }


def mock_hourly(tz, season_start, today_iso):
    random.seed(4242)
    days = {}
    d = date.fromisoformat(season_start)
    end = date.fromisoformat(today_iso)
    shape = {9: .7, 10: 1.0, 11: 1.1, 12: .9, 13: .95, 14: .8, 15: .6, 16: .35, 17: .15}
    while d < end:
        if d.weekday() != 0 or d.month in (7, 8):
            base = 120 if d.month in (7, 8) else 45
            base *= 1.4 if d.weekday() >= 5 else 1.0
            days[d.isoformat()] = {str(h): [int(base * f * random.uniform(.8, 1.2)),
                                            int(base * f * random.uniform(.6, .9))]
                                   for h, f in shape.items()}
        d += timedelta(days=1)
    return {"schema": HOURLY_SCHEMA, "generatedAt": datetime.now(tz).isoformat(),
            "timezone": str(tz), "mock": True, "source": "MOCK sample data",
            "eventNames": SALES_EVENT_NAMES.split(","), "timedEvents": {},
            "untimedEvents": {}, "firstDay": next(iter(days), None),
            "lastDay": next(reversed(days), None), "days": days}

# ------------------------------------------------------------- result parsing

def parse_availability(raw, tz, exclude_ids=None):
    """Return {(iso_date, "HH:MM"): {"available": int, "capacity": int}}.

    exclude_ids drops named event instances (config.excludeEventIds) before the
    per-slot sum, so holds that were never on sale online cannot advertise
    admissions the checkout will not sell.
    """
    exclude_ids = set(exclude_ids or ())
    field_list = raw.get("resultFieldList") if isinstance(raw, dict) else None
    if not field_list:
        raise RuntimeError(
            f"Unexpected report result shape. Keys: {list(raw.keys()) if isinstance(raw, dict) else type(raw)}"
        )
    cols = {str(f.get("fieldName", "")).lower(): (f.get("values") or []) for f in field_list}

    def col(*needles):
        for name, values in cols.items():
            if any(n in name for n in needles):
                return values
        return None

    times = col("starttime", "start time", "eventstart")
    avail = col("availablequantity", "available")
    cap = col("capacity")
    ids = col("eventid")
    if times is None or avail is None or cap is None:
        raise RuntimeError(f"Could not identify report columns. Found: {list(cols.keys())}")
    if exclude_ids and ids is None:
        raise RuntimeError(
            "config.excludeEventIds is set but the report returned no EventId column, "
            "so blocked instances cannot be identified. Refusing to publish unfiltered "
            f"availability. Columns found: {list(cols.keys())}")

    out = {}
    dropped = []
    for i, t in enumerate(times):
        try:
            dt = datetime.fromisoformat(str(t)).astimezone(tz)
        except ValueError:
            continue
        if ids is not None and i < len(ids) and str(ids[i]) in exclude_ids:
            dropped.append(f"{dt:%Y-%m-%d %H:%M} ({ids[i]})")
            continue
        key = (dt.date().isoformat(), dt.strftime("%H:%M"))
        a = int(float(avail[i])) if i < len(avail) and avail[i] is not None else 0
        c = int(float(cap[i])) if i < len(cap) and cap[i] is not None else 0
        if key in out:  # multiple instances in one slot: sum
            out[key]["available"] += a
            out[key]["capacity"] += c
        else:
            out[key] = {"available": a, "capacity": c}

    if dropped:
        print(f"Excluded {len(dropped)} event instance(s) via config.excludeEventIds: "
              + ", ".join(sorted(dropped)))
    unused = exclude_ids - {str(x) for x in (ids or [])}
    if unused:
        # Stale entries are harmless but they hide real drift -- once ACME
        # deletes a hold, the id should come out of config.json too.
        print(f"NOTE: {len(unused)} excludeEventIds no longer appear in the report "
              f"(safe to remove from config.json): {', '.join(sorted(unused))}",
              file=sys.stderr)
    return out


# --------------------------------------------------------------- mock data

def mock_availability(config, tz, past_days, future_days):
    """Plausible August pattern, including past finals for analytics testing."""
    random.seed(20260813)
    now = datetime.now(tz)
    out = {}
    slots8 = ["09:00", "10:00", "11:00", "12:00", "13:00", "14:00", "15:00", "16:00"]
    cap = 200
    for d in past_days:
        dow = date.fromisoformat(d).weekday()
        heavy = dow in (3, 4, 5)  # Thu/Fri/Sat sell out
        for j, slot in enumerate(slots8):
            if heavy:
                avail = 0 if j < 7 else random.choice([0, 0, 40])
            else:
                avail = int(cap * random.uniform(0.0, 0.35)) if j < 5 else int(cap * random.uniform(0.2, 0.6))
            out[(d, slot)] = {"available": avail, "capacity": cap}
    for i, d in enumerate(future_days):
        for j, slot in enumerate(slots8):
            slot_dt = datetime.fromisoformat(f"{d}T{slot}").replace(tzinfo=tz)
            if i == 0:
                if slot_dt < now or j < len(slots8) * 0.5:
                    avail = 0
                else:
                    avail = random.choice([0, 1, 1, 13, int(cap * 0.6)])
            elif i in (1, 2):
                avail = int(cap * random.uniform(0.0, 0.5))
            else:
                avail = int(cap * random.uniform(0.4, 0.9))
            out[(d, slot)] = {"available": avail, "capacity": cap}
    return out


# ---------------------------------------------------------------- small utils

# ------------------------------------------------------------ visitor origin

US_STATES = {
    "AL": "Alabama", "AK": "Alaska", "AZ": "Arizona", "AR": "Arkansas",
    "CA": "California", "CO": "Colorado", "CT": "Connecticut", "DE": "Delaware",
    "DC": "District of Columbia", "FL": "Florida", "GA": "Georgia", "HI": "Hawaii",
    "ID": "Idaho", "IL": "Illinois", "IN": "Indiana", "IA": "Iowa",
    "KS": "Kansas", "KY": "Kentucky", "LA": "Louisiana", "ME": "Maine",
    "MD": "Maryland", "MA": "Massachusetts", "MI": "Michigan", "MN": "Minnesota",
    "MS": "Mississippi", "MO": "Missouri", "MT": "Montana", "NE": "Nebraska",
    "NV": "Nevada", "NH": "New Hampshire", "NJ": "New Jersey", "NM": "New Mexico",
    "NY": "New York", "NC": "North Carolina", "ND": "North Dakota", "OH": "Ohio",
    "OK": "Oklahoma", "OR": "Oregon", "PA": "Pennsylvania", "RI": "Rhode Island",
    "SC": "South Carolina", "SD": "South Dakota", "TN": "Tennessee", "TX": "Texas",
    "UT": "Utah", "VT": "Vermont", "VA": "Virginia", "WA": "Washington",
    "WV": "West Virginia", "WI": "Wisconsin", "WY": "Wyoming",
    "PR": "Puerto Rico", "VI": "U.S. Virgin Islands", "GU": "Guam",
}
_NAME_TO_ABBR = {v.upper(): k for k, v in US_STATES.items()}


def normalize_state(raw_state, raw_country):
    """Map one ACME address to ("US", "ND") / ("INTL", "Canada") / (None, None).

    ACME stores the state free-text: the same place arrives as "North Dakota"
    and as "ND", and the field also holds Canadian provinces and European
    regions ("Manitoba", "Catalunya", "Wiltshire") when the visitor is not from
    the US. Country is the better signal but is blank on ~17% of rows, so fall
    back to recognising the state string.
    """
    s = (raw_state or "").strip()
    c = (raw_country or "").strip()
    cu = c.upper()
    is_us = cu in ("UNITED STATES", "USA", "US", "U.S.", "UNITED STATES OF AMERICA")

    abbr = None
    su = s.upper()
    if su in US_STATES:
        abbr = su
    elif su in _NAME_TO_ABBR:
        abbr = _NAME_TO_ABBR[su]

    if is_us or (not c and abbr):
        return ("US", abbr) if abbr else (None, None)
    if c:
        return ("INTL", c if not is_us else None) if not is_us else (None, None)
    return (None, None)


def origin_query_expression(event_names):
    """Transactions: GA ticket quantity by visit date and customer address.

    Aggregated server-side by (date, state, country) — no names, emails or
    street addresses are ever requested, so nothing identifying leaves ACME.
    """
    return {
        "collectionName": "Transactions",
        "findQueries": [
            {"fieldName": "TransactionType", "fieldValue": "Sale", "operator": "contains"},
            {"fieldName": "EventName", "fieldValue": event_names, "operator": "contains"},
        ],
        "findFields": [
            {"fieldName": "EventStartTime", "include": True},
            {"fieldName": "CustomerAddressState", "include": True},
            {"fieldName": "CustomerAddressCountry", "include": True},
            {"fieldName": "Quantity", "include": True},
        ],
        "sortFields": [],
        "groupFields": [
            {"fieldName": "EventStartTime", "groupFunction": "DayMonthYear"},
            {"fieldName": "CustomerAddressState", "groupFunction": None},
            {"fieldName": "CustomerAddressCountry", "groupFunction": None},
        ],
        "summaryFields": [{"fieldName": "Quantity", "summaryFunction": "Sum"}],
        "countFields": [],
        "limit": 0,
    }


def capture_query_expression(event_names, require_zip):
    """Ticket counts by day and sale channel, optionally only where a ZIP exists.

    Running this twice — once plain, once with the `exists` filter — gives a
    capture rate without ever returning a ZIP, a name or a customer id. Grouping
    by the ZIP value instead would work but would pull ~38k rows of visitor
    geography into the repo to answer a question about staff workflow.
    """
    queries = [
        {"fieldName": "TransactionType", "fieldValue": "Sale", "operator": "contains"},
        {"fieldName": "EventName", "fieldValue": event_names, "operator": "contains"},
    ]
    if require_zip:
        queries.append({"fieldName": "ZipCode", "fieldValue": None, "operator": "exists"})
    return {
        "collectionName": "Transactions",
        "findQueries": queries,
        "findFields": [
            {"fieldName": "EventStartTime", "include": True},
            {"fieldName": "SaleChannel", "include": True},
            {"fieldName": "Quantity", "include": True},
        ],
        "sortFields": [],
        "groupFields": [
            {"fieldName": "EventStartTime", "groupFunction": "DayMonthYear"},
            {"fieldName": "SaleChannel", "groupFunction": None},
        ],
        "summaryFields": [{"fieldName": "Quantity", "summaryFunction": "Sum"}],
        "countFields": [],
        "limit": 0,
    }


def compute_capture(tz, season_start, today_iso, event_names):
    """Monthly address-capture rate per sale channel.

    Online checkout always collects an address, so its rate is ~100% and is not
    a measure of anything. The number that matters is Pos: the front desk asking
    for a ZIP. That rate is a staff-workflow metric, so it is reported per month
    to be readable as a trend rather than as daily noise.
    """
    def pull(require_zip):
        raw = execute_report(
            ORIGIN_REPORT_ID, capture_query_expression(event_names, require_zip),
            "EventStartTime",
            datetime.fromisoformat(season_start).replace(tzinfo=tz),
            datetime.fromisoformat(today_iso).replace(hour=23, minute=59, second=59, tzinfo=tz))
        cols = {str(f.get("fieldName", "")): (f.get("values") or [])
                for f in (raw.get("resultFieldList") or [])}
        out = collections.Counter()
        for d, ch, q in zip(cols.get("EventStartTime", []), cols.get("SaleChannel", []),
                            cols.get("Quantity", [])):
            try:
                out[(str(d)[:7], (ch or "").strip() or "(none)")] += int(float(q))
            except (ValueError, TypeError):
                continue
        return out

    total, withzip = pull(False), pull(True)
    months = sorted({m for m, _ in total})
    channels = sorted({c for _, c in total}, key=lambda c: -sum(
        v for (m, ch), v in total.items() if ch == c))
    rows = []
    for ch in channels:
        series = []
        for m in months:
            t = total.get((m, ch), 0)
            if t < 50:            # too thin to read as a rate
                series.append({"month": m, "tickets": t, "pct": None})
            else:
                series.append({"month": m, "tickets": t,
                               "pct": round(100 * withzip.get((m, ch), 0) / t)})
        if sum(s["tickets"] for s in series) >= 100:
            rows.append({"channel": ch, "months": series})
    return {"months": months, "channels": rows,
            "note": "Share of ticket sales where a ZIP was captured. Online checkout "
                    "requires one, so only the staffed channels measure anything."}


# Bump whenever compute_origin changes the SHAPE of origin.json (a new block, a
# renamed field). The daily gate means a stale file would otherwise sit there for
# up to 24h after a deploy, and the monitor would quietly render nothing for the
# new section — which is exactly what happened when `capture`, `months` and
# `years` were added.
ORIGIN_SCHEMA = 3


def origin_due(tz, refresh_hours):
    """Should the origin report run this time round?

    Visitor origin moves by the week, so re-querying it every 15 minutes would
    burn an extra report round trip and rewrite a 13KB file ~100 times a day for
    no new information. Gate on the age of the file we already have. Because a
    failed or skipped run simply leaves the old file in place, the next 15-minute
    tick retries — no separate schedule to keep in sync.
    """
    if os.environ.get("ACME_FORCE_ORIGIN") == "1":
        return True, "forced by ACME_FORCE_ORIGIN"
    if not ORIGIN_PATH.exists():
        return True, "no origin.json yet"
    try:
        prev = json.loads(ORIGIN_PATH.read_text())
        last = datetime.fromisoformat(prev["generatedAt"])
    except (ValueError, KeyError, TypeError, json.JSONDecodeError):
        return True, "origin.json unreadable"
    if prev.get("schema") != ORIGIN_SCHEMA:
        return True, (f"schema {prev.get('schema')} -> {ORIGIN_SCHEMA}; "
                      "the file predates a change to what the monitor reads")
    age = (datetime.now(tz) - last).total_seconds() / 3600
    # Allow one run interval of slack, else a 24h thresholdon a 15-minute cron
    # drifts a little later every day until it wanders across midnight.
    if age >= max(0.0, refresh_hours - 0.25):
        return True, f"last refreshed {age:.1f}h ago"
    return False, f"last refreshed {age:.1f}h ago"


def run_origin_report(tz, season_start, today_iso, event_names):
    start = datetime.fromisoformat(season_start).replace(tzinfo=tz)
    end = datetime.fromisoformat(today_iso).replace(hour=23, minute=59, second=59, tzinfo=tz)
    return execute_report(ORIGIN_REPORT_ID, origin_query_expression(event_names),
                          "EventStartTime", start, end)


def _bucket():
    return {"total": 0, "known": 0, "states": collections.Counter(),
            "intl": collections.Counter()}


def compute_origin(raw, config, tz, today_iso):
    """Weekly visitor-origin series plus a current-window snapshot.

    The whole season is re-derived from ACME on every run rather than appended
    to, so refunds and late-arriving orders correct past weeks instead of
    fossilising the first number we happened to see.
    """
    cols = {str(f.get("fieldName", "")): (f.get("values") or [])
            for f in (raw.get("resultFieldList") or [])}
    dates = cols.get("EventStartTime") or []
    states = cols.get("CustomerAddressState") or []
    countries = cols.get("CustomerAddressCountry") or []
    qtys = cols.get("Quantity") or []
    if not dates:
        raise RuntimeError(f"Origin report returned no rows. Columns: {list(cols)}")

    region = [s.upper() for s in config.get("regionStates", ["MN", "SD", "MT", "WI", "IA"])]
    weeks, months, years = {}, {}, {}
    current, totals = collections.Counter(), collections.Counter()
    cur_from = (date.fromisoformat(today_iso) - timedelta(days=6)).isoformat()

    for i, d in enumerate(dates):
        d_iso = str(d)[:10]
        try:
            qty = int(float(qtys[i]))
        except (ValueError, TypeError, IndexError):
            continue
        scope, place = normalize_state(states[i] if i < len(states) else "",
                                       countries[i] if i < len(countries) else "")
        dt = date.fromisoformat(d_iso)
        wk = (dt - timedelta(days=dt.weekday())).isoformat()
        # Accumulate week, month and year together. Weeks are the operating view
        # but go stale as a list once there are a few seasons of them; months and
        # years are what make a multi-year trend readable.
        periods = [weeks.setdefault(wk, _bucket()),
                   months.setdefault(d_iso[:7], _bucket()),
                   years.setdefault(d_iso[:4], _bucket())]
        for p in periods:
            p["total"] += qty
        w = periods[0]
        totals["total"] += qty
        if d_iso >= cur_from:
            current["total"] += qty
        if scope == "US" and place:
            for p in periods:
                p["known"] += qty; p["states"][place] += qty
            totals["known"] += qty
            if d_iso >= cur_from:
                current["known"] += qty; current[place] += qty
        elif scope == "INTL" and place:
            for p in periods:
                p["known"] += qty; p["intl"][place] += qty
            totals["known"] += qty
            if d_iso >= cur_from:
                current["known"] += qty; current["__intl__"] += qty

    def bucketize(state_counts, intl_counts, known):
        nd = state_counts.get("ND", 0)
        reg = sum(v for k, v in state_counts.items() if k in region)
        intl = sum(intl_counts.values())
        rest = known - nd - reg - intl
        pct = lambda v: round(100 * v / known) if known else 0
        return {
            "nd": {"tickets": nd, "pct": pct(nd)},
            "region": {"tickets": reg, "pct": pct(reg),
                       "states": [k for k, _ in sorted(
                           ((k, v) for k, v in state_counts.items() if k in region),
                           key=lambda x: -x[1])]},
            "us": {"tickets": rest, "pct": pct(rest),
                   "states": [k for k, _ in sorted(
                       ((k, v) for k, v in state_counts.items()
                        if k != "ND" and k not in region), key=lambda x: -x[1])[:5]]},
            "intl": {"tickets": intl, "pct": pct(intl),
                     "places": [k for k, _ in intl_counts.most_common(3)]},
        }

    today_week = (date.fromisoformat(today_iso)
                  - timedelta(days=date.fromisoformat(today_iso).weekday())).isoformat()
    week_list = []
    for wk in sorted(weeks):
        w = weeks[wk]
        week_list.append({
            "week": wk,
            "label": date.fromisoformat(wk).strftime("%b %-d"),
            # The current week is still accruing visits; its share percentages are
            # usable but its ticket count is not comparable to a finished week.
            "partial": wk == today_week,
            "tickets": w["total"],
            "known": w["known"],
            "unknownPct": round(100 * (w["total"] - w["known"]) / w["total"]) if w["total"] else 0,
            "buckets": bucketize(w["states"], w["intl"], w["known"]),
            "topStates": [[k, v] for k, v in w["states"].most_common(6)],
        })

    def rollup(store, label):
        out = []
        for key in sorted(store):
            b = store[key]
            out.append({
                "period": key,
                "label": label(key),
                "tickets": b["total"],
                "known": b["known"],
                "unknownPct": (round(100 * (b["total"] - b["known"]) / b["total"])
                               if b["total"] else 0),
                "buckets": bucketize(b["states"], b["intl"], b["known"]),
                "topStates": [[k, v] for k, v in b["states"].most_common(8)],
            })
        return out

    month_list = rollup(months, lambda k: date.fromisoformat(k + "-01").strftime("%b %Y"))
    year_list = rollup(years, lambda k: k)
    this_month = today_iso[:7]
    this_year = today_iso[:4]
    for m in month_list:
        m["partial"] = m["period"] == this_month
    for y in year_list:
        y["partial"] = y["period"] == this_year

    cur_states = collections.Counter({k: v for k, v in current.items()
                                      if k in US_STATES})
    cur_known = current.get("known", 0)
    top = [{"state": k, "name": US_STATES[k], "tickets": v,
            "pct": round(100 * v / cur_known) if cur_known else 0}
           for k, v in cur_states.most_common(10)]

    return {
        "schema": ORIGIN_SCHEMA,
        "generatedAt": datetime.now(tz).isoformat(),
        "seasonStart": config.get("seasonStart", "2026-07-04"),
        "regionStates": region,
        "source": "ACME Transactions — Quantity by EventStartTime and customer address. "
                  "Aggregated in ACME; no personal data is requested or stored.",
        "coverage": {
            "tickets": totals["total"],
            "withAddress": totals["known"],
            "pct": round(100 * totals["known"] / totals["total"]) if totals["total"] else 0,
            "note": "Share of ticket sales carrying a usable address. Door sales rarely "
                    "capture one, so percentages below are of tickets we can place, not "
                    "of all visitors.",
        },
        "current": {
            "from": cur_from, "to": today_iso,
            "tickets": current.get("total", 0),
            "known": cur_known,
            "intlTickets": current.get("__intl__", 0),
            "topStates": top,
        },
        "weeks": week_list,
        "months": month_list,
        "years": year_list,
    }


def slot_label(hhmm):
    h, m = map(int, hhmm.split(":"))
    suffix = "AM" if h < 12 else "PM"
    h12 = h % 12 or 12
    return f"{h12}:{m:02d} {suffix}"


def load_json(path, default):
    if path.exists():
        try:
            return json.loads(path.read_text())
        except json.JSONDecodeError:
            pass
    return default


def dow_name(iso_date):
    return calendar.day_name[date.fromisoformat(iso_date).weekday()]


# ---------------------------------------------------------------- history

def load_history():
    return load_json(HISTORY_PATH, {"snapshots": []})


def compute_velocity(history, day_iso, now):
    """Tickets/hour sold for a given day over roughly the last 3 hours of snapshots."""
    points = []
    for snap in history.get("snapshots", []):
        try:
            t = datetime.fromisoformat(snap["t"])
        except (KeyError, ValueError):
            continue
        if (now - t).total_seconds() > 3 * 3600:
            continue
        day = snap.get("days", {}).get(day_iso)
        if day is not None:
            points.append((t, day.get("sold", 0)))
    if len(points) < 2:
        return None
    points.sort(key=lambda p: p[0])
    (t0, s0), (t1, s1) = points[0], points[-1]
    hours = (t1 - t0).total_seconds() / 3600
    if hours < 0.4:
        return None
    return max(0.0, (s1 - s0) / hours)


def sellout_times_from_history(history, day_iso, capacities):
    """{slot: iso_time_or_None} — first snapshot at which each slot hit 0 remaining."""
    out = {}
    for snap in sorted(history.get("snapshots", []), key=lambda s: s.get("t", "")):
        day = snap.get("days", {}).get(day_iso)
        if not day:
            continue
        for slot, sold in day.get("slots", {}).items():
            cap = capacities.get(slot)
            if cap and sold >= cap and slot not in out:
                out[slot] = snap["t"]
    return {slot: out.get(slot) for slot in capacities}


def update_history(history, availability, now):
    snap = {"t": now.isoformat(), "days": {}}
    for day in availability["days"]:
        if not day.get("closed"):
            snap["days"][day["date"]] = {
                "sold": day["totalSold"],
                "slots": {s["time"]: s["sold"] for s in day["slots"]},
            }
    history["snapshots"].append(snap)
    cutoff = now - timedelta(hours=HISTORY_KEEP_HOURS)
    history["snapshots"] = [
        s for s in history["snapshots"]
        if datetime.fromisoformat(s["t"]) >= cutoff
    ]
    return history



# ---------------------------------------------------------------- closures

CLOSURES_PATH = ROOT / "closures.json"
SITE_HOURS_PATH = DATA_DIR / "site-hours.json"  # last good read of the hours page
DOW_NAMES = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]


def closure_reason(d, closures):
    """Return a human-readable closure reason for date d, or None if open.

    Order of precedence, first match wins:
      1. openDates      one-off days that are open whatever the weekly pattern says
      2. holidays       one-off closed days
      3. siteWeeklyClosures   weekly pattern read from the hours page, for the
                              date ranges the site publishes
      4. weeklyClosures hand-maintained pattern, only for dates the site
                        does not cover (or when the site has never been read)
    """
    d_iso = d.isoformat()
    for o in closures.get("openDates", []):
        if o.get("date") == d_iso:
            return None
    for h in closures.get("holidays", []):
        if h.get("date") == d_iso:
            return h.get("name", "Holiday")
    dow = DOW_NAMES[d.weekday()]

    def in_range(w):
        return w.get("validFrom", "") <= d_iso <= w.get("validThrough", "")

    def reason(w):
        label = (w.get("label") or "seasonal hours").split(" (")[0]
        return f"Closed {dow}s ({label})"

    site = [w for w in closures.get("siteWeeklyClosures", []) if in_range(w)]
    if site:
        # A day is closed only if every site season covering it closes it.
        if all(dow in w.get("daysClosed", []) for w in site):
            return reason(site[0])
        return None
    for w in closures.get("weeklyClosures", []):
        if in_range(w) and dow in w.get("daysClosed", []):
            return reason(w)
    return None


def load_closures(config, now):
    """Merge the hours page's structured data with the hand-maintained file.

    The hours page is read at most every `hoursRefreshHours` (default 1) and
    the last good read is kept in data/site-hours.json, so a failed fetch or a
    page that loses its markup never blanks the schedule. Returns
    (closures, source) where source describes where the weekly pattern came
    from: "site", "site-cache" or "manual".
    """
    manual = load_json(CLOSURES_PATH, {})
    closures = dict(manual)
    if MOCK or config.get("hoursFromSite", True) is False:
        return closures, {"weekly": "manual"}

    url = config.get("hoursUrl") or manual.get("sourceUrl") or "https://www.trlibrary.com/visit/hours"
    match = config.get("hoursDescriptionMatch", "museum")
    cache = load_json(SITE_HOURS_PATH, {})
    refresh_h = config.get("hoursRefreshHours", 1)
    due = True
    try:
        checked = datetime.fromisoformat(cache["checkedAt"])
        due = (now - checked) >= timedelta(hours=refresh_h)
    except (KeyError, ValueError, TypeError):
        pass
    if os.environ.get("ACME_FORCE_HOURS") == "1" or cache.get("sourceUrl") != url:
        due = True

    weekly_source = "site-cache"
    if due:
        fresh = site_hours.fetch_site_hours(url, match)
        cache = dict(cache, checkedAt=now.isoformat(), sourceUrl=url)
        if fresh:
            cache.update(fetchedAt=now.isoformat(), hours=fresh, lastError=None)
            weekly_source = "site"
        else:
            cache["lastError"] = "fetch or parse failed; keeping last good read"
        SITE_HOURS_PATH.write_text(json.dumps(cache, indent=1))

    hours = cache.get("hours")
    if not hours:
        print("WARNING: no hours read from the site yet; using closures.json only.", file=sys.stderr)
        return closures, {"weekly": "manual", "sourceUrl": url, "lastError": cache.get("lastError")}

    try:
        age = now - datetime.fromisoformat(cache["fetchedAt"])
        if age > timedelta(days=3):
            print(f"::warning::Hours page has not been read successfully for {age.days} days; "
                  "weekly hours are from the last good copy.", file=sys.stderr)
    except (KeyError, ValueError, TypeError):
        pass

    closures["siteWeeklyClosures"] = hours.get("weeklyClosures", [])
    # One-off dates: the file and the site are combined. The file is listed
    # first, so for a date both name, the file's wording is the one shown.
    closures["holidays"] = list(manual.get("holidays", [])) + list(hours.get("holidays", []))
    closures["openDates"] = list(manual.get("openDates", [])) + list(hours.get("openDates", []))
    print(f"Hours from {weekly_source}: {len(closures['siteWeeklyClosures'])} seasons, "
          f"{len(hours.get('holidays', []))} site holidays, {len(hours.get('openDates', []))} site open dates.")
    return closures, {"weekly": weekly_source, "sourceUrl": url,
                      "fetchedAt": cache.get("fetchedAt"), "lastError": cache.get("lastError")}


def acme_open_dates(slot_data, today_iso):
    """Dates from today on that ACME has on sale: {date: {"slots", "capacity", "sold"}}."""
    out = {}
    for (d_iso, _t), rec in slot_data.items():
        cap = max(0, rec.get("capacity", 0))
        if d_iso < today_iso or cap <= 0:
            continue
        o = out.setdefault(d_iso, {"slots": 0, "capacity": 0, "sold": 0})
        o["slots"] += 1
        o["capacity"] += cap
        o["sold"] += cap - max(0, min(rec.get("available", 0), cap))
    return out

# ---------------------------------------------------------------- lead curves

def update_leads(leads, slot_data, today_iso, tz):
    """Record the first-seen pct sold for each future date at each days-out."""
    by_date = {}
    for (d_iso, hhmm), rec in slot_data.items():
        by_date.setdefault(d_iso, []).append(rec)
    today = date.fromisoformat(today_iso)
    for d_iso, recs in by_date.items():
        d = date.fromisoformat(d_iso)
        days_out = (d - today).days
        if days_out < 0:
            continue
        # Keep the file bounded over a full year: daily resolution inside 30
        # days, weekly beyond that.
        if days_out > 30 and days_out % 7 != 0:
            continue
        cap = sum(r["capacity"] for r in recs)
        sold = cap - sum(min(r["available"], r["capacity"]) for r in recs)
        entry = leads.setdefault(d_iso, {"obs": {}})
        key = str(days_out)
        if key not in entry["obs"]:
            entry["obs"][key] = {
                "sold": sold,
                "capacity": cap,
                "pct": round(100 * sold / cap) if cap else 0,
                "at": datetime.now(tz).isoformat(),
            }
    return leads


# ---------------------------------------------------------------- archive

def archive_month_path(d_iso):
    return ARCHIVE_DIR / f"{d_iso[:7]}.json"


def load_archive_record(d_iso):
    month = load_json(archive_month_path(d_iso), {})
    return month.get(d_iso)


def save_archive_record(d_iso, record):
    path = archive_month_path(d_iso)
    month = load_json(path, {})
    month[d_iso] = record
    ARCHIVE_DIR.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(dict(sorted(month.items())), indent=1))


def write_archive_index():
    """data/archive/index.json — lets the calendar page discover archive months."""
    months = sorted(p.stem for p in ARCHIVE_DIR.glob("*.json") if p.stem != "index")
    (ARCHIVE_DIR / "index.json").write_text(json.dumps({"months": months}))


def update_archive(slot_data, leads, history, today_iso):
    """Write final outcomes for every past date present in the report window."""
    by_date = {}
    for (d_iso, hhmm), rec in slot_data.items():
        if d_iso < today_iso:
            by_date.setdefault(d_iso, {})[hhmm] = rec

    archived = 0
    for d_iso, slots in sorted(by_date.items()):
        existing = load_archive_record(d_iso) or {}
        capacities = {t: r["capacity"] for t, r in slots.items()}
        slot_records = {}
        total_cap = total_sold = 0
        for t in sorted(slots):
            cap = max(0, slots[t]["capacity"])
            remaining = max(0, min(slots[t]["available"], cap))
            sold = cap - remaining
            total_cap += cap
            total_sold += sold
            slot_records[t] = {"capacity": cap, "sold": sold, "soldOut": remaining <= 0}

        sellouts = sellout_times_from_history(history, d_iso, capacities)
        # Preserve anything richer we captured earlier (live sellout times, leads)
        prev_sellouts = existing.get("selloutTimes", {})
        sellouts = {t: sellouts.get(t) or prev_sellouts.get(t) for t in capacities}

        lead_entry = leads.get(d_iso, {}).get("obs", {}) or existing.get("leadCurve", {})
        baseline = lead_entry.get("0", {}).get("sold")
        record = {
            "date": d_iso,
            "dow": dow_name(d_iso),
            "capacity": total_cap,
            "sold": total_sold,
            "pctSold": round(100 * total_sold / total_cap) if total_cap else 0,
            "fullySoldOut": total_cap > 0 and all(r["soldOut"] for r in slot_records.values()),
            "slots": slot_records,
            "selloutTimes": sellouts,
            "leadCurve": lead_entry,
            "dayOfTickets": (total_sold - baseline) if baseline is not None else None,
        }
        save_archive_record(d_iso, record)
        archived += 1
        leads.pop(d_iso, None)  # archived; no longer a future date
    return archived


def load_recent_archive(today_iso, lookback_days):
    """Archive records for the lookback window, newest last."""
    today = date.fromisoformat(today_iso)
    records = []
    months = set()
    for i in range(1, lookback_days + 1):
        months.add((today - timedelta(days=i)).isoformat()[:7])
    data = {}
    for m in sorted(months):
        data.update(load_json(ARCHIVE_DIR / f"{m}.json", {}))
    for i in range(lookback_days, 0, -1):
        d_iso = (today - timedelta(days=i)).isoformat()
        if d_iso in data:
            records.append(data[d_iso])
    return records


# ---------------------------------------------------------------- analytics

def compute_analytics(records, lookback_days, today_iso, tz):
    """Day-of-week sell-out behavior over the lookback window."""
    per_dow = {}
    for rec in records:
        per_dow.setdefault(rec["dow"], []).append(rec)

    dows = {}
    for dow, recs in per_dow.items():
        pcts = [r["pctSold"] for r in recs]
        sold_out_days = [r for r in recs if r.get("fullySoldOut")]
        day_of = [r["dayOfTickets"] for r in recs if r.get("dayOfTickets") is not None]

        # Per-slot sell-out rate (how often each entry time ended sold out)
        slot_rates = {}
        for r in recs:
            for t, s in r.get("slots", {}).items():
                slot_rates.setdefault(t, []).append(1 if s["soldOut"] else 0)
        slot_rates = {t: round(sum(v) / len(v), 2) for t, v in sorted(slot_rates.items())}

        # Typical first entry time still available at end of day
        first_avail = []
        for r in recs:
            open_slots = [t for t, s in sorted(r.get("slots", {}).items()) if not s["soldOut"]]
            first_avail.append(open_slots[0] if open_slots else None)
        non_null = sorted(t for t in first_avail if t)
        typical_first = non_null[len(non_null) // 2] if non_null else None

        # Observed sell-out clock times (when a slot's last ticket went)
        sellout_clocks = []
        for r in recs:
            times = [v for v in (r.get("selloutTimes") or {}).values() if v]
            if times and r.get("fullySoldOut"):
                sellout_clocks.append(max(times)[11:16])

        dows[dow] = {
            "daysObserved": len(recs),
            "medianFinalPctSold": round(statistics.median(pcts)) if pcts else None,
            "fullSelloutRate": round(len(sold_out_days) / len(recs), 2) if recs else None,
            "fullSelloutCount": len(sold_out_days),
            "medianDayOfTickets": round(statistics.median(day_of)) if day_of else None,
            "slotSelloutRate": slot_rates,
            "typicalFirstAvailableAtEndOfDay": slot_label(typical_first) if typical_first else (
                "none — fully sold out" if first_avail and all(t is None for t in first_avail) else None),
            "observedFullSelloutClockTimes": sellout_clocks or None,
        }

    return {
        "generatedAt": datetime.now(tz).isoformat(),
        "lookbackDays": lookback_days,
        "windowEnd": today_iso,
        "recentDays": [
            {
                "date": r["date"], "dow": r["dow"], "pctSold": r["pctSold"],
                "fullySoldOut": r.get("fullySoldOut", False),
                "soldOutSlots": sum(1 for s in r.get("slots", {}).values() if s["soldOut"]),
                "slotCount": len(r.get("slots", {})),
                "dayOfTickets": r.get("dayOfTickets"),
            }
            for r in records
        ],
        "byDayOfWeek": dows,
    }


def compute_month_outlook(records, availability, tz):
    """Compose a short, friendly narrative: what this month has looked like and
    what to expect. Rendered verbatim by the 'outlook' text widget."""
    now = datetime.now(tz)
    month_name = now.strftime("%B")
    heading = f"What to Expect in {month_name}"
    n = len(records)
    if n < 3:
        return {
            "heading": heading,
            "text": ("The Library uses timed-entry tickets, and busy days can sell out — "
                     "sometimes well before midday. Reserving tickets online before arriving "
                     "is the surest way in."),
            "updatedAt": now.isoformat(),
        }

    pcts = [r["pctSold"] for r in records]
    med = round(statistics.median(pcts))
    full = sum(1 for r in records if r.get("fullySoldOut"))
    morning_days = 0
    first_opens = []
    for r in records:
        slots = sorted(r.get("slots", {}).items())
        if any(s["soldOut"] for _, s in slots[:3]):
            morning_days += 1
        open_slots = [t for t, s in slots if not s["soldOut"]]
        first_opens.append(open_slots[0] if open_slots else None)

    sentences = []
    if med >= 90:
        s = (f"{month_name} has been busy: over the last {n} days, daily ticket sales "
             f"reached a median {med}% of capacity")
        s += f", and {full} {'day' if full == 1 else 'days'} sold out completely." if full else "."
        sentences.append(s)
    elif med >= 65:
        sentences.append(f"{month_name} has been steady: over the last {n} days, daily ticket "
                         f"sales reached a median {med}% of capacity.")
    else:
        sentences.append(f"{month_name} has had good availability, with daily ticket sales at "
                         f"a median {med}% of capacity over the last {n} days.")

    if morning_days / n >= 0.5:
        opens = sorted(t for t in first_opens if t)
        typical = slot_label(opens[len(opens) // 2]) if opens else None
        s = f"Mornings go first — morning entry times sold out on {morning_days} of those days"
        s += f", often leaving {typical} or later as the earliest way in." if typical else "."
        sentences.append(s)

    upcoming = [d for d in availability["days"][1:8] if not d.get("closed")]
    hot = sum(1 for d in upcoming if d["selloutRisk"] in ("high", "sold_out"))
    if upcoming and hot >= max(1, len(upcoming) // 2):
        sentences.append(f"The week ahead looks similar: {hot} of the next {len(upcoming)} open "
                         "days are likely to sell out.")
    elif upcoming and hot:
        sentences.append(f"In the week ahead, {hot} {'day looks' if hot == 1 else 'days look'} "
                         "likely to sell out.")

    sentences.append("Reserving tickets online before arriving is strongly recommended, "
                     "especially for mornings and weekends."
                     if med >= 65 else
                     "Advance tickets guarantee an entry time.")

    return {"heading": heading, "text": " ".join(sentences), "updatedAt": now.isoformat()}


# ------------------------------------------------------------- availability

def checkout_config(config):
    """Where a date/time link into ACME's checkout points, or None if switched off.

    {"url", "eventId"}: widgets build  url?eventId=<id>&date=<slot iso>  which
    opens the order page with that day and entry time already chosen.
    """
    c = config.get("checkout") or {}
    if not c.get("enabled", True) or not c.get("url") or not c.get("eventId"):
        return None
    return {"url": c["url"], "eventId": c["eventId"]}


def booking_horizon(slot_data, today_iso):
    """How far ahead tickets can currently be bought.

    This is the last date ACME has GA events scheduled, not the last date with
    seats left — a visitor asking "how far out can I book?" wants the end of the
    published calendar. The availability report already asks a full year ahead
    (futureDaysAhead), so if the last event is sooner than that, the calendar
    genuinely stops there rather than the query running out of road.

    Returned as a flag the widgets can show as a footnote, deliberately not as
    anything that changes a visitor's next action.
    """
    dates = sorted({d for (d, _t), rec in slot_data.items()
                    if d >= today_iso and rec.get("capacity", 0) > 0})
    if not dates:
        return None
    last = dates[-1]
    days_out = (date.fromisoformat(last) - date.fromisoformat(today_iso)).days
    # If the schedule reaches the edge of what we asked for, we cannot tell
    # where it really ends, so say nothing rather than imply a hard stop.
    if days_out >= 364:
        return None
    return {
        "lastDate": last,
        "daysOut": days_out,
        "label": date.fromisoformat(last).strftime("%B %-d, %Y"),
        "openDays": len(dates),
        "note": "Last date with General Admission events on the ACME calendar. "
                "Not a sell-out date — it is how far ahead the schedule is published.",
    }


def build_availability(slot_data, config, tz, history, analytics, closures=None):
    now = datetime.now(tz)
    days_ahead = config.get("daysAhead", 7)
    lim_pct = config.get("limitedThresholdPct", 15)
    lim_min = config.get("limitedThresholdMin", 10)

    by_date = {}
    for (d_iso, hhmm), rec in slot_data.items():
        if d_iso >= now.date().isoformat():
            by_date.setdefault(d_iso, {})[hhmm] = rec

    days_out = []
    for i in range(days_ahead + 1):
        d = now.date() + timedelta(days=i)
        d_iso = d.isoformat()
        day_label = "Today" if i == 0 else ("Tomorrow" if i == 1 else d.strftime("%a %b %-d"))
        day_slots = by_date.get(d_iso)
        reason = closure_reason(d, closures or {})

        if day_slots and reason:
            on_sale = any(rec.get("capacity", 0) > 0 for rec in day_slots.values())
            if on_sale and config.get("closureConflictPolicy", "acme") == "acme":
                # ACME is what a visitor can actually buy: show the day as open.
                # main() records the mismatch in data/closures.json.
                reason = None
            else:
                print(f"WARNING: {d_iso} is marked closed ({reason}) but ACME has "
                      f"{len(day_slots)} slots — closure wins for display. "
                      "Check the hours page and closures.json vs ACME.", file=sys.stderr)
                day_slots = None

        if not day_slots:
            days_out.append({
                "date": d_iso, "dayLabel": day_label, "closed": True, "slots": [],
                "closedReason": reason,
                "status": "closed", "selloutRisk": "none",
                "riskNote": f"Closed — {reason}" if reason else "Closed",
                "totalCapacity": 0, "totalSold": 0, "pctSold": 0,
                "soldOutSlots": 0, "firstAvailable": None,
            })
            continue

        slots = []
        total_cap = total_sold = sold_out_count = 0
        first_available = first_available_iso = None
        for t in sorted(day_slots):
            rec = day_slots[t]
            cap = max(0, rec["capacity"])
            remaining = max(0, min(rec["available"], cap))
            sold = cap - remaining
            slot_dt = datetime.fromisoformat(f"{d_iso}T{t}").replace(tzinfo=tz)
            # A slot counts as "past" one hour after its start: entry during the
            # in-progress hour is still possible.
            past = i == 0 and slot_dt + timedelta(minutes=60) <= now
            if past:
                status = "past"
            elif remaining <= 0:
                status = "sold_out"
            elif remaining <= max(lim_min, cap * lim_pct / 100):
                status = "limited"
            else:
                status = "available"
            if status == "sold_out":
                sold_out_count += 1
            # Checkout sells a slot until it starts; "past" above is about entry.
            bookable = status in ("available", "limited") and slot_dt > now
            if status in ("available", "limited") and first_available is None:
                first_available = slot_label(t)
            if bookable and first_available_iso is None:
                first_available_iso = slot_dt.isoformat()
            total_cap += cap
            total_sold += sold
            slots.append({
                "time": t, "label": slot_label(t), "capacity": cap,
                "sold": sold, "remaining": remaining, "status": status,
                # Start time with its Mountain offset: the value ACME's checkout
                # takes in ?date= to open on this exact slot.
                "iso": slot_dt.isoformat(),
            })

        pct = round(100 * total_sold / total_cap) if total_cap else 0
        future = [s for s in slots if s["status"] != "past"]
        all_out = bool(future) and all(s["status"] == "sold_out" for s in future)

        if i == 0 and slots and not future:
            # After close: today is over — stop urging action on it
            risk, note, reason = "none", "Today's entries have ended.", "Today's entries have ended"
            status = "ended"
        else:
            risk, note, reason = day_risk(d_iso, i, pct, all_out, slots, tz, now, history, analytics)
            status = ("sold_out" if all_out else
                      "selling_fast" if risk == "high" else
                      "limited" if pct >= 60 else "available")

        days_out.append({
            "date": d_iso, "dayLabel": day_label, "closed": False,
            "totalCapacity": total_cap, "totalSold": total_sold, "pctSold": pct,
            "soldOutSlots": sold_out_count, "firstAvailable": first_available,
            "firstAvailableIso": first_available_iso,
            "status": status, "selloutRisk": risk, "riskNote": note, "riskReason": reason,
            "slots": slots,
        })

    return {
        "generatedAt": now.isoformat(),
        "timezone": str(tz),
        "today": now.date().isoformat(),
        "ticketsUrl": config.get("ticketsUrl", "https://www.trlibrary.com/tickets"),
        "checkout": checkout_config(config),
        "structuredData": config.get("structuredData") or {},
        # Stamped so sample data can never be mistaken for real downstream.
        "mock": True if MOCK else None,
        "bookingHorizon": booking_horizon(slot_data, now.date().isoformat()),
        "days": days_out,
    }


def day_risk(d_iso, day_index, pct, all_out, slots, tz, now, history, analytics):
    """Risk = supply vs expected demand for this weekday, not just pct sold.

    Returns (risk, note, reason): note is a full sentence including a call to
    action; reason is the CTA-free observation so each widget can append its
    own context-appropriate action without doubling up.
    """
    def r(risk, reason, action=None, dash=True):
        note = reason + ((" \u2014 " if dash else ". ") + action + "." if action else ".")
        return risk, note, reason

    if all_out:
        return r("sold_out", "Sold out \u2014 no remaining time slots")

    dow = dow_name(d_iso)
    dowa = (analytics or {}).get("byDayOfWeek", {}).get(dow, {})
    remaining = sum(s["remaining"] for s in slots if s["status"] in ("available", "limited"))
    day_of_demand = dowa.get("medianDayOfTickets")  # walk-up + same-day online

    if day_index == 0:
        velocity = compute_velocity(history, d_iso, now) or 0.0
        hist_rate = 0.0
        if day_of_demand:
            open_hours = max(1.0, len([s for s in slots]))  # ~1 slot per hour
            hist_rate = day_of_demand / open_hours
        rate = max(velocity, hist_rate)
        if rate > 1 and remaining > 0:
            projected = now + timedelta(hours=remaining / rate)
            close_dt = datetime.fromisoformat(f"{d_iso}T{slots[-1]['time']}").replace(tzinfo=tz)
            if projected <= close_dt:
                t = projected.strftime("%-I:%M %p")
                src = "today's pace" if velocity >= hist_rate else f"typical {dow} walk-up demand"
                return r("high", f"Based on {src}, remaining tickets may be gone by about {t}")
        if pct >= 85:
            return r("high", "Very few tickets remain today", "buy online before you drive")
        if pct >= 65:
            return r("medium", "Today is filling up", "buying online is recommended")
        return r("low", "Good availability today")

    # ---- Future days: what has same-day demand done to this weekday recently?
    n = dowa.get("daysObserved", 0)
    if day_of_demand is not None and remaining <= day_of_demand:
        return r("high", f"Recent {dow}s have sold {day_of_demand}+ tickets on the day "
                 "itself \u2014 more than what's left", "Reserve in advance", dash=False)
    if n >= 2:
        sellout_rate = dowa.get("fullSelloutRate") or 0
        median_final = dowa.get("medianFinalPctSold") or 0
        first_end = dowa.get("typicalFirstAvailableAtEndOfDay")
        if sellout_rate >= 0.5 and pct >= 25:
            return r("high", f"{dowa.get('fullSelloutCount')} of the last {n} {dow}s "
                     "sold out completely", "reserve in advance")
        if median_final >= 90 and pct >= 25:
            reason = f"{dow}s have been selling out"
            if first_end and "none" not in str(first_end):
                reason += f" \u2014 recently only {first_end} or later entry remained"
            return r("high", reason, "Reserve in advance", dash=False)
    # Percent-sold fallback (early sell-through at a distance implies risk)
    threshold_high = 80 - day_index * 5
    threshold_med = 55 - day_index * 5
    if pct >= threshold_high:
        return r("high", "Expected to sell out", "reserve in advance")
    if pct >= threshold_med:
        return r("medium", "Filling up", "advance tickets recommended")
    return r("low", "Good availability")


# ------------------------------------------------------------------- main

def main():
    config = json.loads(CONFIG_PATH.read_text())
    tz = ZoneInfo(config.get("timezone", "America/Denver"))
    now = datetime.now(tz)
    today_iso = now.date().isoformat()
    days_ahead = config.get("daysAhead", 7)
    horizon = max(days_ahead, config.get("futureDaysAhead", 365))
    # ACME_LOOKBACK_DAYS overrides for one-off archive backfills (e.g. season start)
    lookback = env_int("ACME_LOOKBACK_DAYS", config.get("lookbackDays", 15))
    DATA_DIR.mkdir(exist_ok=True)

    if MOCK:
        # Refuse to clobber real data with samples. MOCK turns on automatically
        # whenever ACME_API_KEY is absent — including in a fresh clone with no
        # .env — so an ordinary `python scripts/fetch_availability.py` would
        # quietly overwrite every committed data file with plausible-looking
        # fiction: uniform capacities, invented sales. It is only obvious if you
        # happen to read the one line of stdout saying so.
        existing = load_json(OUTPUT_PATH, None)
        if existing and not existing.get("mock") and os.environ.get("MOCK_OVERWRITE") != "1":
            sys.exit(
                f"MOCK mode (no ACME_API_KEY) but {OUTPUT_PATH.name} holds real data "
                f"from {existing.get('generatedAt')}. Refusing to overwrite it with "
                "samples.\nSet ACME_API_KEY (a .env at the repo root works) to run for "
                "real, or MOCK_OVERWRITE=1 if you genuinely want sample data here.")
        print("MOCK mode (no ACME_API_KEY set) — generating sample data.")
        past = [(now.date() - timedelta(days=i)).isoformat() for i in range(lookback, 0, -1)]
        future = [(now.date() + timedelta(days=i)).isoformat() for i in range(days_ahead + 1)]
        slot_data = mock_availability(config, tz, past, future)
        for i in range(days_ahead + 1, 90):  # sparse advance sales further out
            d = (now.date() + timedelta(days=i)).isoformat()
            for slot in ["09:00", "11:00", "13:00", "15:00"]:
                pct = max(0.02, 0.5 - i * 0.005)
                slot_data[(d, slot)] = {"available": int(200 * (1 - pct)), "capacity": 200}
    else:
        raw = run_report(tz, horizon, lookback)
        RAW_PATH.write_text(json.dumps(raw, indent=2)[:4_000_000])
        slot_data = parse_availability(raw, tz, config.get("excludeEventIds") or {})
        print(f"Parsed {len(slot_data)} (date, slot) pairs from report.")
        if not any(d >= today_iso for d, _ in slot_data):
            raise RuntimeError("Report returned no current/future slot data — refusing to publish.")

    closures, hours_source = load_closures(config, now)
    history = load_history()
    leads = load_json(LEADS_PATH, {})

    archived = update_archive(slot_data, leads, history, today_iso)
    print(f"Archive updated ({archived} past days in window).")

    records = load_recent_archive(today_iso, lookback)
    analytics = compute_analytics(records, lookback, today_iso, tz)
    print(f"Analytics over {len(records)} archived days "
          f"({', '.join(sorted(set(r['dow'] for r in records))) or 'none yet'}).")

    availability = build_availability(slot_data, config, tz, history, analytics, closures)
    analytics["monthOutlook"] = compute_month_outlook(records, availability, tz)
    leads = update_leads(leads, slot_data, today_iso, tz)
    history = update_history(history, availability, now)
    write_archive_index()

    # Advance reservations beyond the widget window -> compact future.json
    window_end = (now.date() + timedelta(days=days_ahead)).isoformat()
    # Cross-check the schedule against ACME. A date the schedule calls closed
    # but ACME has on sale is a mismatch somebody needs to look at; by default
    # ACME wins for display, because that is what a visitor can actually buy.
    acme_wins = config.get("closureConflictPolicy", "acme") == "acme"
    on_sale = acme_open_dates(slot_data, today_iso)
    closed_dates, conflicts = {}, []
    for i in range(366):
        d = now.date() + timedelta(days=i)
        r = closure_reason(d, closures)
        if not r:
            continue
        d_iso = d.isoformat()
        if d_iso in on_sale:
            conflicts.append(dict(on_sale[d_iso], date=d_iso, scheduleSays=r,
                                  shownAs="open" if acme_wins else "closed"))
            if acme_wins:
                continue
        closed_dates[d_iso] = r
    for c in conflicts:
        print(f"::warning::{c['date']} is closed in the schedule ({c['scheduleSays']}) but ACME has "
              f"{c['slots']} slots on sale ({c['sold']} sold). Shown as {c['shownAs']}. "
              "Fix the hours page, closures.json or ACME so they agree.", file=sys.stderr)
    (DATA_DIR / "closures.json").write_text(json.dumps(
        {"generatedAt": now.isoformat(), "timezone": str(tz), "hoursSource": hours_source,
         "dates": closed_dates, "conflicts": conflicts}, indent=1))
    print(f"closures.json: {len(closed_dates)} closed dates in the next year, "
          f"{len(conflicts)} schedule/ACME mismatches.")

    future_days = {}
    for (d_iso, t), rec in slot_data.items():
        if d_iso in closed_dates:
            continue  # closed (and, if ACME disagrees, the policy says closure wins)
        if d_iso > window_end:
            f = future_days.setdefault(d_iso, {"capacity": 0, "sold": 0, "soldOutSlots": 0, "slotCount": 0})
            cap = max(0, rec["capacity"])
            remaining = max(0, min(rec["available"], cap))
            if remaining > 0 and t < f.get("_first", "99:99"):
                f["_first"] = t
            f["capacity"] += cap
            f["sold"] += cap - remaining
            f["slotCount"] += 1
            if cap and remaining <= 0:
                f["soldOutSlots"] += 1
    for d_iso, f in future_days.items():
        f["pct"] = round(100 * f["sold"] / f["capacity"]) if f["capacity"] else 0
        first = f.pop("_first", None)
        if first:  # earliest slot with seats left, for the widgets' checkout links
            f["firstIso"] = datetime.fromisoformat(f"{d_iso}T{first}").replace(tzinfo=tz).isoformat()
    (DATA_DIR / "future.json").write_text(json.dumps(
        {"generatedAt": now.isoformat(), "days": dict(sorted(future_days.items()))}, indent=1))
    print(f"future.json: {len(future_days)} days of advance sales beyond the widget window.")

    # ---- Year-to-date stats for the monitor (data/stats.json)
    year = str(now.year)

    # Inventory-derived figures. Kept because the risk model and the archive
    # run on them -- NOT a source of truth for tickets sold (see module docs).
    ytd_records = []
    for p in sorted(ARCHIVE_DIR.glob(f"{year}-*.json")):
        if p.stem != "index":
            ytd_records.extend(load_json(p, {}).values())
    ytd_completed = sum(r.get("sold", 0) for r in ytd_records)

    # Season sell-through: of the admissions we actually put on sale on days that
    # have now happened, what share went. Both halves come from the Events
    # report, so this is a capacity-utilisation rate and cannot exceed 100% --
    # it is deliberately NOT the ticket count in the "sales" block, which is
    # ~7% higher because it includes the door and can oversell a slot.
    st_cap = sum(r.get("capacity", 0) for r in ytd_records)
    st_sold = sum(r.get("sold", 0) for r in ytd_records)
    st_dates = sorted(r.get("date") for r in ytd_records if r.get("date"))
    sell_through = {
        "capacity": st_cap,
        "sold": st_sold,
        "pct": round(100 * st_sold / st_cap) if st_cap else 0,
        "days": len(ytd_records),
        "firstDay": st_dates[0] if st_dates else None,
        "lastDay": st_dates[-1] if st_dates else None,
        "note": "Admissions sold / admissions offered, completed days only, from the Events "
                "report. Capacity utilisation, not a ticket count.",
    }
    today_day = next((d for d in availability["days"] if d["date"] == today_iso), None)
    today_sold = today_day["totalSold"] if today_day else 0
    today_future_slots_sold = sum(
        sl["sold"] for sl in (today_day["slots"] if today_day else []) if sl["status"] != "past")
    upcoming_window = sum(d["totalSold"] for d in availability["days"][1:] if not d.get("closed"))
    future_outstanding = sum(f["sold"] for f in future_days.values())
    inventory = {
        "ytdSoldCompletedDays": ytd_completed,
        "todaySold": today_sold,
        "ytdSoldIncludingToday": ytd_completed + today_sold,
        "outstandingFutureSold": today_future_slots_sold + upcoming_window + future_outstanding,
        "todayFutureSlotsSold": today_future_slots_sold,
        "note": "Derived from Capacity - AvailableQuantity. Undercounts real sales: "
                "General Admission only, and floors at capacity on days that sell past it. "
                "Use the 'sales' block for any reported ticket number.",
    }

    # Authoritative sold + checked-in counts from TicketAnalytics. A failure
    # here must not take the widgets down, so fall back to the last good block
    # and flag it stale rather than publishing an inventory-derived number
    # under a label that says "tickets sold".
    prev_stats = load_json(STATS_PATH, {})
    sales, sales_stale = None, False
    if MOCK:
        print("MOCK mode — reusing any previous sales block.")
        sales = prev_stats.get("sales")
        sales_stale = sales is not None
    else:
        try:
            raw_sales = run_sales_report(tz, year)
            RAW_SALES_PATH.write_text(json.dumps(raw_sales, indent=2)[:4_000_000])
            sales = parse_sales(raw_sales, today_iso)
            t = sales["total"]
            print(f"Sales: {t['sold']:,} sold ({t['arrivedToDate']:,} arrived to date, "
                  f"{t['futureArrivals']:,} upcoming), {t['checkedIn']:,} checked in.")
        except Exception as e:  # noqa: BLE001 — availability must still publish
            print(f"WARNING: sales report failed ({e}); keeping last known figures.",
                  file=sys.stderr)
            sales = prev_stats.get("sales")
            sales_stale = sales is not None
    if sales is None:
        print("WARNING: no sales figures available yet.", file=sys.stderr)

    stats = {
        "generatedAt": now.isoformat(),
        "year": year,
        "salesSource": "ACME TicketAnalytics — TicketQuantity (tickets on orders) "
                       "and CheckedInCount (scans), by EventStartTime.",
        "salesEventNames": SALES_EVENT_NAMES.split(","),
        "salesGeneratedAt": (prev_stats.get("salesGeneratedAt") if sales_stale
                             else (now.isoformat() if sales else None)),
        "salesStale": sales_stale,
        "sales": sales,
        "inventory": inventory,
        "sellThrough": sell_through,
    }
    STATS_PATH.write_text(json.dumps(stats, indent=1))

    # Visitor origin. A failure here must not take the widgets or the monitor
    # down, so keep the last good file and carry on.
    due, why = origin_due(tz, config.get("originRefreshHours", 24))
    if MOCK:
        print("MOCK mode — skipping origin report.")
    elif not due:
        print(f"Origin: skipped ({why}); refreshes every "
              f"{config.get('originRefreshHours', 24)}h.")
    else:
        try:
            print(f"Origin: refreshing ({why}).")
            origin_raw = run_origin_report(
                tz, config.get("seasonStart", "2026-07-04"), today_iso,
                config.get("originEventNames", "General Admission"))
            origin = compute_origin(origin_raw, config, tz, today_iso)
            # Capture rate is about staff workflow, not visitors, but it shares
            # this job's daily cadence and its source collection.
            try:
                origin["capture"] = compute_capture(
                    tz, config.get("seasonStart", "2026-07-04"), today_iso,
                    config.get("captureEventNames", "General Admission,Walk-Up"))
                pos = next((c for c in origin["capture"]["channels"]
                            if c["channel"] == "Pos"), None)
                if pos:
                    recent = [m for m in pos["months"] if m["pct"] is not None]
                    if recent:
                        print(f"Capture: Pos ZIP capture {recent[-1]['pct']}% in "
                              f"{recent[-1]['month']} (was {recent[0]['pct']}% in "
                              f"{recent[0]['month']})")
            except Exception as exc:  # noqa: BLE001
                print(f"WARNING: capture rate failed ({exc}); origin still written",
                      file=sys.stderr)
            ORIGIN_PATH.write_text(json.dumps(origin, indent=1))
            cur = origin["current"]
            lead = cur["topStates"][0] if cur["topStates"] else None
            print(f"Origin: {origin['coverage']['pct']}% of {origin['coverage']['tickets']:,} "
                  f"tickets placed, {len(origin['weeks'])} weeks"
                  + (f"; last 7 days led by {lead['name']} at {lead['pct']}%" if lead else ""))
        except Exception as exc:  # noqa: BLE001 — best-effort, never fatal
            print(f"WARNING: origin report failed ({exc}); keeping previous origin.json",
                  file=sys.stderr)

    # Hourly attendance by entry time (monitor heatmap). Best-effort: keep the
    # last good file on any failure.
    due, why = hourly_due(tz, config.get("hourlyRefreshHours", 6))
    if MOCK:
        if not HOURLY_PATH.exists() or load_json(HOURLY_PATH, {}).get("mock"):
            HOURLY_PATH.write_text(json.dumps(mock_hourly(
                tz, config.get("seasonStart", "2026-07-04"), today_iso)))
            print("MOCK mode — wrote sample hourly.json.")
    elif not due:
        print(f"Hourly: skipped ({why}); refreshes every "
              f"{config.get('hourlyRefreshHours', 6)}h.")
    else:
        try:
            print(f"Hourly: refreshing ({why}).")
            season_start = config.get("seasonStart", "2026-07-04")
            h_start = datetime.fromisoformat(season_start).replace(tzinfo=tz)
            h_end = (now - timedelta(days=1)).replace(hour=23, minute=59, second=59, microsecond=0)
            h_raw = execute_report(SALES_REPORT_ID, hourly_query_expression(),
                                   "EventStartTime", h_start, h_end)
            hourly = compute_hourly(h_raw, tz, season_start, today_iso, closed_dates)
            HOURLY_PATH.write_text(json.dumps(hourly, separators=(",", ":")))
            print(f"Hourly: {len(hourly['days'])} days, timed events "
                  f"{list(hourly['timedEvents'])}, untimed {list(hourly['untimedEvents'])}.")
        except Exception as exc:  # noqa: BLE001 — best-effort, never fatal
            print(f"WARNING: hourly report failed ({exc}); keeping previous hourly.json",
                  file=sys.stderr)

    OUTPUT_PATH.write_text(json.dumps(availability, indent=2))
    ANALYTICS_PATH.write_text(json.dumps(analytics, indent=2))
    LEADS_PATH.write_text(json.dumps(leads, indent=1))
    HISTORY_PATH.write_text(json.dumps(history))
    open_days = sum(1 for d in availability["days"] if not d["closed"])
    print(f"Wrote availability ({open_days} open days), analytics, leads, history.")


if __name__ == "__main__":
    main()
