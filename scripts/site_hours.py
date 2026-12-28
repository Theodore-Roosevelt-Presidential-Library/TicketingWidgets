"""Read operating hours from the public hours page's schema.org JSON-LD.

The hours page on trlibrary.com is the source of truth for when the Library
is open. This module turns its structured data into the same shapes the
hand-maintained closures.json uses, so the pipeline can prefer the site and
fall back to the file.

What is read:

* ``openingHoursSpecification`` -> seasonal weekly pattern. The page lists
  museum, retail store and restaurant hours in one array; only entries whose
  ``description`` matches ``match`` (default "museum") are used. Days missing
  from a season are closed that season.
* ``specialOpeningHoursSpecification`` -> one-off dates. An entry with no
  ``opens``, or with ``opens == closes``, is a closure (a holiday); any other
  entry is a special open day (for example an extra Monday in a holiday week).
  The site does not publish these yet; they are picked up as soon as it does.

Nothing here raises on bad input: ``fetch_site_hours`` returns ``None`` and
the caller keeps the last good copy.
"""

import json
import re
import urllib.request
from datetime import date, timedelta

DOW_NAMES = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]
USER_AGENT = "trpl-ticketing-widgets/1.0 (+https://ticketing.labs.trlibrary.com)"
MAX_SPECIAL_SPAN_DAYS = 31  # ignore a "special" entry longer than this: it is a season, not a date

_LD_RE = re.compile(
    r"<script[^>]+type=[\"']application/ld\+json[\"'][^>]*>(.*?)</script>",
    re.IGNORECASE | re.DOTALL)


def extract_json_ld(html):
    """Return every parseable JSON-LD block in the page."""
    blocks = []
    for m in _LD_RE.finditer(html or ""):
        try:
            blocks.append(json.loads(m.group(1).strip()))
        except (json.JSONDecodeError, ValueError):
            continue
    return blocks


def _collect(node, key, out):
    if isinstance(node, dict):
        v = node.get(key)
        if isinstance(v, dict):
            out.append(v)
        elif isinstance(v, list):
            out.extend(x for x in v if isinstance(x, dict))
        for child in node.values():
            _collect(child, key, out)
    elif isinstance(node, list):
        for child in node:
            _collect(child, key, out)


def _days(value):
    """Normalise dayOfWeek ('Monday', 'https://schema.org/Monday', list) to names."""
    if isinstance(value, str):
        value = [value]
    out = []
    for v in value or []:
        if isinstance(v, str):
            name = v.rstrip("/").rsplit("/", 1)[-1].strip().capitalize()
            if name in DOW_NAMES and name not in out:
                out.append(name)
    return out


def _iso(value):
    """Return YYYY-MM-DD from a date or datetime string, else None."""
    if not isinstance(value, str) or len(value) < 10:
        return None
    try:
        return date.fromisoformat(value[:10]).isoformat()
    except ValueError:
        return None


def _season_label(description, match):
    """'Winter museum hours' -> 'Winter hours'; 'Spring museum weekday hours' -> 'Spring hours'."""
    label = re.sub(re.escape(match), " ", description or "", flags=re.IGNORECASE)
    label = re.sub(r"\b(weekday|weekend)s?\b", " ", label, flags=re.IGNORECASE)
    label = " ".join(label.split())
    return label or "Seasonal hours"


def parse_site_hours(html, match="museum"):
    """Parse the hours page. Returns a dict, or None if no usable weekly hours.

    {"weeklyClosures": [{label, daysClosed, validFrom, validThrough}],
     "holidays": [{date, name}], "openDates": [{date, name}]}
    """
    blocks = extract_json_ld(html)
    weekly, special = [], []
    _collect(blocks, "openingHoursSpecification", weekly)
    _collect(blocks, "specialOpeningHoursSpecification", special)

    m = (match or "").lower()
    matched = [s for s in weekly if m and m in str(s.get("description", "")).lower()]
    if not matched and weekly and not any(s.get("description") for s in weekly):
        matched = weekly  # page lists a single venue with no descriptions

    seasons = {}
    for s in matched:
        start, end = _iso(s.get("validFrom")), _iso(s.get("validThrough"))
        days = _days(s.get("dayOfWeek"))
        if not start or not end or start > end or not days or not s.get("opens"):
            continue
        season = seasons.setdefault((start, end), {"open": [], "label": None})
        for d in days:
            if d not in season["open"]:
                season["open"].append(d)
        season["label"] = season["label"] or _season_label(s.get("description"), m)

    weekly_closures = [
        {"label": v["label"],
         "daysClosed": [d for d in DOW_NAMES if d not in v["open"]],
         "validFrom": start, "validThrough": end}
        for (start, end), v in sorted(seasons.items())
    ]
    if not weekly_closures:
        return None

    holidays, open_dates = {}, {}
    for s in special:
        start = _iso(s.get("validFrom"))
        end = _iso(s.get("validThrough")) or start
        if not start or start > end:
            continue
        d0, d1 = date.fromisoformat(start), date.fromisoformat(end)
        if (d1 - d0).days > MAX_SPECIAL_SPAN_DAYS:
            continue
        opens, closes = s.get("opens"), s.get("closes")
        is_closed = not opens or opens == closes
        name = s.get("name") or s.get("description") or ("Holiday" if is_closed else "Special hours")
        d = d0
        while d <= d1:
            (holidays if is_closed else open_dates)[d.isoformat()] = str(name)
            d += timedelta(days=1)

    return {
        "weeklyClosures": weekly_closures,
        "holidays": [{"date": d, "name": n} for d, n in sorted(holidays.items())],
        "openDates": [{"date": d, "name": n} for d, n in sorted(open_dates.items())],
    }


def fetch_site_hours(url, match="museum", timeout=30):
    """Fetch and parse the hours page. Returns None on any failure."""
    try:
        req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept": "text/html"})
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            html = resp.read().decode("utf-8", errors="replace")
    except Exception as e:  # network, HTTP, TLS: all mean "keep the last good copy"
        print(f"site hours: could not fetch {url}: {e}")
        return None
    parsed = parse_site_hours(html, match)
    if parsed is None:
        print(f"site hours: no usable '{match}' openingHoursSpecification at {url}")
    return parsed
