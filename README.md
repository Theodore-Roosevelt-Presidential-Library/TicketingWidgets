# TicketingWidgets

Embeddable JavaScript widgets that help visitors plan their trip to the Theodore Roosevelt Presidential Library — showing which timed-entry slots are sold out, warning when a day is likely to sell out, and suggesting better days to visit. Data comes from the ACME ticketing system's Reporting API, refreshed every 15 minutes by GitHub Actions and served as static JSON from GitHub Pages. No servers, no exposed API keys.

## How it works

```
ACME Reporting API ──(GitHub Action, every 15 min)──> data/availability.json
                                                            │
trlibrary.com/visit  <──(one <script> embed)── GitHub Pages CDN
```

1. `.github/workflows/update-availability.yml` runs on a 15-minute cron.
2. `scripts/fetch_availability.py` executes the "TRPL: 2026 Availability" report (definition `69c18975669b758620b4c586`), which returns one row per GA time slot with `EventStartTime`, `AvailableQuantity`, and `Capacity`. The date range is set dynamically each run (today → +7 days). The script computes sold-out status and sell-out risk (using sales pace from `data/history.json`) and writes `data/availability.json`.
3. GitHub Pages serves the JSON and `widgets/trpl-tickets.js` with permissive CORS, so the widgets work on trlibrary.com.

## The widgets

Add the script once per page, then drop in any container:

```html
<script src="https://ticketing.labs.trlibrary.com/widgets/trpl-tickets.js" defer></script>

<!-- Sell-out alert banner (homepage / tickets page) -->
<div data-trpl-widget="alert"></div>

<!-- Today + next 2 days time-slot grid -->
<div data-trpl-widget="timeslots"></div>

<!-- Week-ahead "best days to visit" planner -->
<div data-trpl-widget="planner"></div>

<!-- Date picker: live slots for the next 8 days, day-of-week forecast beyond -->
<div data-trpl-widget="datecheck"></div>

<!-- Month outlook: narrative text ("what we're seeing this month and what to expect") -->
<div data-trpl-widget="outlook"></div>

<!-- Year-at-a-glance reservation heatmap (archive + live window + last-year ghosts) -->
<div data-trpl-widget="calendar"></div>
```

**Month outlook** renders a short narrative composed by the pipeline each run from live sales data (e.g. "August has been busy: over the last 15 days, daily ticket sales reached a median 94% of capacity. Mornings go first…"). Supports `data-hide-heading` and `data-hide-cta`.

**Reservation calendar** is both an embeddable widget (`data-trpl-widget="calendar"`, options `data-hide-heading`, `data-hide-legend`, `data-hide-cta`) and a standalone page at [/calendar.html](https://ticketing.labs.trlibrary.com/calendar.html) built on the same widget. It's a year-at-a-glance heatmap of how full each day has been, drawn from the permanent archive plus the live window, with a year picker once multiple years exist. It starts sparse (collection began August 2026) and fills in daily; once the archive holds a prior year, future dates show last year's same-date pattern as a dashed ghost overlay for planning around historically busy stretches.

**Check Your Date** lets a visitor pick any future date. Inside the live window it shows real slot availability; beyond it, it forecasts from recent day-of-week behavior ("Saturdays have been selling out — by day's end the earliest entry still open was typically 1:00 PM") with a per-slot outlook strip, plus a seasonality caveat for dates more than ~45 days out.

### Floating sell-out banner (Google Tag Manager)

Sitewide banner docked lower-left. Shows only when there's something worth saying (medium+ risk or sold-out slots); dismissing hides it for the rest of the Mountain-Time day across all pages (localStorage). Stays silent if data is stale. Install as a GTM Custom HTML tag on All Pages:

```html
<script>window.TRPL_FLOAT = { minRisk: "medium" };</script>
<script src="https://ticketing.labs.trlibrary.com/widgets/trpl-float.js" async></script>
```

The banner includes a primary Buy Tickets button plus a smaller "See today's availability" link (default `https://www.trlibrary.com/tickets#available`). Dismissal is keyed to the Mountain-Time date, so it reappears the next day if that day also triggers. Options via `window.TRPL_FLOAT`: `minRisk` ("low" | "medium" | "high"), `ticketsUrl`, `availabilityUrl`, `dataUrl`. Consider a GTM trigger exception on the tickets page itself.

### Styling

Widgets match the TRPL Brand Identity System as implemented on trlibrary.com (verified against the live theme): buttons are Frutiger bold, sentence case, Deep Orange `#E7805D` with Dark Gray `#25282A` text and 2px radius — identical to the site's Tickets/Donate buttons; section headers are Frutiger bold uppercase; big headlines (alert banner) are Dharma Gothic E uppercase in Night Sky `#092A4D`. Guide colors only: Bright Forest `#8FC895` (available), Sunset Orange `#FC924E` (filling up), Deep Orange (high risk accents), Night Sky (sold out), Sand `#D1CCBD` surfaces. trlibrary.com self-hosts the fonts under family names `Clearface`, `Dharma Gothic E`, and `Frutiger` — all present in the widget font stacks, so the real fonts render automatically on the site with no extra loading. For off-site embeds without the fonts, pass a font CSS URL via `data-fonts-css` on the script tag (or `window.TRPL_FONTS_CSS`; for the float banner, `TRPL_FLOAT.fontsCss`). Override via CSS variables on any ancestor: `--trpl-tw-display`, `--trpl-tw-body`, `--trpl-tw-caption`, `--trpl-tw-cta`, `--trpl-tw-forest`, `--trpl-tw-night`, `--trpl-tw-bright`, `--trpl-tw-sand`, `--trpl-tw-warn`, `--trpl-tw-border`. Optional attributes per container: `data-url`, `data-tickets-url`, and `data-hide-cta` to hide the Buy Tickets button (alert, timeslots, and planner) — e.g. `<div data-trpl-widget="planner" data-hide-cta></div>`. Widgets self-refresh every 5 minutes and fail silently if data is unreachable — they will never break the host page.

Preview everything at [https://ticketing.labs.trlibrary.com](https://ticketing.labs.trlibrary.com); staff monitor at [https://ticketing.labs.trlibrary.com/monitor.html](https://ticketing.labs.trlibrary.com/monitor.html).

## One-time setup

1. **Get an ACME API key.** API keys are tied to an ACME user. Have your ACME Backoffice admin create a username-only integration user (e.g. `api-website-widgets`) with permission to run reports, then — as an ACME client — submit the "Requesting an API Key" checklist to ACME Product Support (see [ACME's guide](https://developers.acmeticketing.com/support/solutions/articles/33000248661-working-with-acme-apis)). While waiting, a temporary session key (`GET /v2/b2b/customer/session`) can be used for testing only.
2. **Add the secret.** Repo → Settings → Secrets and variables → Actions → New repository secret: `ACME_API_KEY`. Optional repository *variables*: `ACME_REPORT_ID` (defaults to `69c18975669b758620b4c586`), `ACME_SALES_REPORT_ID` (defaults to `6a9acc9efdf8e0b5bcb2fb12`), `ACME_SALES_EVENT_NAMES` (defaults to `General Admission,Flex Tickets,Walk-Up`), `ACME_API_BASE` (defaults to production; use a sandbox URL for testing). Report date ranges are set dynamically by the script — no Backoffice changes needed.
3. **Enable GitHub Pages.** Repo → Settings → Pages → Deploy from branch → `main` / root. The custom domain `ticketing.labs.trlibrary.com` is set via the `CNAME` file — add a DNS CNAME record pointing it to `theodore-roosevelt-presidential-library.github.io` and enable "Enforce HTTPS".
4. **Run it.** Actions → "Update availability data" → Run workflow. Check `data/availability.json` and the demo page.

Until a key is added, the script runs in mock mode and generates plausible sample data, so the widgets and demo page work end to end.

## Closures (operating days & holidays)

**Structured data.** On any page with a widget, the script adds one schema.org JSON-LD block: a `ReserveAction` carrying the checkout link template, and one `Offer` per open day in the live window (in stock, limited or sold out; tickets left; booking link). It attaches to the Museum entity trlibrary.com already publishes (`structuredData.entityId`), so machines read it as part of the same record. Prices are not included; they live in Drupal. Switch it off with `structuredData.enabled` in `config.json`, or per page with `data-no-structured-data` on a widget container. The feed itself is documented for machines in [`docs/availability-feed.md`](docs/availability-feed.md) and listed in [`llms.txt`](llms.txt).

**Date links into checkout.** Open time slots, planner days, the date check and calendar dates link straight into ACME's checkout with that day and entry time already selected, instead of the tickets page. The link is `checkout.url?eventId=<checkout.eventId>&date=<slot start>` (both set in `config.json`; the pipeline publishes each slot's start as `iso`, each day's `firstAvailableIso`, and `firstIso` per day in `future.json`). A day links to its earliest entry time that still has seats. Sold-out, past and closed dates keep the tickets-page link, as does any container with `data-tickets-url` or `data-no-deep-links`. Set `checkout.enabled` to `false` to turn the links off everywhere. Known limit: if a visitor already has General Admission in their ACME cart, checkout shows that order rather than the linked date.

Operating days come from three places, checked against each other every run. **The hours page** (`trlibrary.com/visit/hours`) is the source of the weekly pattern: `scripts/site_hours.py` reads the museum entries from its schema.org `openingHoursSpecification` JSON-LD at most once an hour and keeps the last good read in `data/site-hours.json`, so a change to seasonal hours in Drupal reaches the widgets without an edit here. **`closures.json`** at the repo root is the hand-maintained backstop for what the page does not publish: `holidays` (one-off closed dates), `openDates` (one-off open dates that override the weekly pattern, such as an extra Monday in a holiday week) and a fallback `weeklyClosures` pattern used only for dates the page does not cover. If the page starts publishing `specialOpeningHoursSpecification`, holidays and special open days are read from it too. **ACME** is the cross-check: a date the schedule calls closed that ACME has on sale is shown as open (what a visitor can actually buy), listed under `conflicts` in `data/closures.json`, raised as a warning on the Action run and flagged at the top of the monitor until the hours page, `closures.json` or ACME is corrected. Set `closureConflictPolicy` to `closure` in `config.json` to keep such days closed instead. Each run resolves all of this into `data/closures.json` (every closed date in the next 365 days with a reason). Widgets honor it everywhere: closed days show named reasons ("Thanksgiving", "Closed Mondays (Fall hours)") in the alert, timeslot, and date-check widgets; the calendar renders future closed dates as closed cells with the reason in the tooltip; and closed dates are excluded from advance-sales data. Holidays still need adding to `closures.json` each year until the site publishes them. Tests: `python -m unittest discover tests`.

## Where the numbers come from

Slot times, remaining tickets, and per-slot capacity all come live from the ACME report — no hardcoded assumptions. A date with no GA event instances renders as "Closed." The seasonal-hours block in `config.json` is only used by mock mode (when no API key is present); thresholds for "few left" labeling (`limitedThresholdPct`/`limitedThresholdMin`) also live there.

## Sell-out prediction & the walk-up problem

Percent-sold alone is misleading: a day can sit at 60% sold the night before and still sell out mid-morning from walk-up demand. Risk is therefore modeled as **supply vs. expected demand for that weekday**:

- Each run also pulls the past `lookbackDays` (15) from ACME and archives every completed day permanently to `data/archive/YYYY-MM.json`: final sell-through, which slots ended sold out, observed sell-out clock times, lead curve (pct sold at each days-out), and same-day ticket count. This archive grows forever — year-over-year comparisons become possible as it accumulates.
- `data/analytics.json` summarizes the lookback window per day of week: median final sell-through, full-sellout rate, per-slot sell-out frequency, typical first entry still open at end of day, and median same-day (walk-up + day-of online) tickets.
- **Future days:** if recent same-weekday days sold more tickets on the day itself than this day has remaining, or the weekday routinely ends ≥90% sold, risk is high regardless of current percent — with concrete copy like "Saturdays have been selling out — recently only 1:00 PM or later entry remained."
- **Today:** projected sell-out time uses the *greater* of observed pace (last 3h of 15-min snapshots in `data/history.json`) and typical same-day demand for the weekday.
- Same-day demand and intraday sell-out times need running snapshots, so those signals mature over the first 1–2 weeks; final-outcome analytics were bootstrapped from ACME immediately.

Tune thresholds in `day_risk()` in `scripts/fetch_availability.py`.

## Internal monitoring

`monitor.html` (noindex, staff-facing — same Pages site) shows the next 8 days with risk and notes, visitor origin by week and month (each with a sell-through column computed from `data/archive/`), per-day-of-week behavior cards (median sell-through, sellout counts, per-slot sell-out heat strip, same-day demand), and the last 15 days of outcomes.

**Hourly attendance by day of week** (on the monitor) is a heatmap of average tickets per operating day by hour, Monday–Sunday. It's meant for choosing program time windows. It reads `data/hourly.json`, which the pipeline writes from a third TicketAnalytics query: the same filter as the sales report, grouped by `EventStartTime` with no group function so each entry slot keeps its clock time. The query runs every `hourlyRefreshHours` (6), and `ACME_FORCE_HOURLY=1` forces a refresh. Notes:

- Hours are Mountain Time, and every slot counts toward the hour it starts in. Only completed days are included, and closed dates are skipped.
- The heatmap shows tickets sold by entry time. `hourly.json` also carries `CheckedInCount`, but the monitor deliberately doesn't show scan data (see the comment in `monitor.html`).
- "Est. on site" carries each arrival forward 1–3 hours. It's an assumption for planning, not a measurement.
- An event type that only ever has one start time per date (for example, an all-day Flex instance) is treated as untimed. It's left out of the cells and listed in the note below the table, so it can't create a fake opening-hour spike.
- If the query fails, the previous file stays in place and the rest of the pipeline publishes as normal.

## Repo layout

```
config.json                       thresholds, tickets URL, mock-mode hours
scripts/fetch_availability.py     ACME API client + transform (stdlib only)
.github/workflows/update-availability.yml
widgets/trpl-tickets.js           embedded widgets (alert, timeslots, planner, datecheck)
widgets/trpl-float.js             floating GTM banner, dismissible per day
data/availability.json            generated — consumed by widgets
data/history.json                 generated — rolling 72h snapshots (intraday pace)
data/leads.json                   generated — pct sold at each days-out lead time
data/analytics.json               generated — day-of-week sell-out behavior
data/archive/YYYY-MM.json         generated — permanent per-day outcomes (YoY)
data/stats.json                   generated — YTD tickets sold + checked in (monitor)
data/hourly.json                  generated — tickets + check-ins by entry hour per day (monitor heatmap)
data/raw-report.json              generated — last raw availability response (debugging)
data/raw-sales.json               generated — last raw sales response (debugging)
index.html                        demo page (served by Pages)
monitor.html                      internal sell-out monitor (staff)
```

## Two reports: availability vs. sales

The pipeline runs **two** ACME reports each cycle, and they are not interchangeable.

| | Availability | Sales |
|---|---|---|
| Collection | `Events` | `TicketAnalytics` |
| Definition | `69c18975669b758620b4c586` (`ACME_REPORT_ID`) | `ACME_SALES_REPORT_ID` |
| Events | General Admission only | General Admission, Flex Tickets, Walk-Up (`ACME_SALES_EVENT_NAMES`) |
| Measures | `AvailableQuantity`, `Capacity` | `TicketQuantity`, `CheckedInCount` |
| Answers | *What's left to sell?* | *What did we sell, and who showed up?* |
| Feeds | widgets, sell-out risk, archive | `data/stats.json` → monitor |

**Ticket counts must come from the sales report.** Inferring sold as `Capacity − AvailableQuantity` undercounts badly, and it was the cause of a reconciliation gap against ACME's "PE: GA Tickets Checked In" report. Measured 2026-07-04 → 2026-09-04:

| Source of gap | Tickets |
|---|---|
| Flex Tickets — not in the availability report's filter | 3,048 |
| Walk-Up — not in the availability report's filter | 2,356 |
| GA undercount from the capacity inference | 7,361 |
| **Total understated** | **12,765** on 115,052 |

Of that GA undercount, 2,302 comes from 22 days that sold *past* their stated capacity, where the subtraction floors at capacity and the excess disappears. The daily error ranged from 1.4% to 21.8%, so no fixed correction factor works. The capacity-derived numbers still exist in `stats.json` under `inventory` because the risk model uses them — nothing user-facing should present them as tickets sold.

The sales report is grouped `DayMonthYear`. ACME's `Day` group function returns day-of-month (1–31), which collapses Jul 8 / Aug 8 / Sep 8 into a single row: correct totals, but impossible to reconcile day by day.

The script sends its own `queryExpression` rather than the saved definition's, so edits to that report in the ACME Backoffice cannot silently move published numbers. If the sales report fails, the script keeps the last known figures, sets `salesStale: true`, and still publishes availability — the widgets never go down because a sales query timed out.

## Season rollover (checklist for 2027 and beyond)

Everything is year-agnostic by design: dates are computed at runtime, the calendar grows a year picker automatically, last-year ghost overlays appear once the archive holds a prior year, and analytics always use the trailing 15 days so risk thresholds adjust to the season on their own. One dependency to remember at season setup: the report filters on the event name `General Admission`. If a new season's events are created in ACME under a different name, the report returns no data and the Action fails loudly (it never publishes wrong numbers) — the fix is updating the report definition's filter in Backoffice, no code change. If hours or slot structures change, nothing needs updating; slot times come live from ACME.

## Notes & caveats

- The parser has been validated against live ACME output (columnar `resultFieldList` with `EventStartTime` / `AvailableQuantity` / `Capacity`). If the report structure ever changes, the Action fails loudly rather than publishing wrong numbers; check `data/raw-report.json`.
- Times displayed are Mountain Time (`America/Denver`), matching Medora.
- GitHub's cron can drift 5–15 minutes under load; the widgets show "Updated X min ago" and soften their language if data is more than 90 minutes old.
- The API key grants whatever its ACME user can do — scope that user to reporting only.
- **Syncing a local clone:** the bot commits `data/` every 15 minutes, so plain pulls often conflict on generated files. Run `./scripts/sync.sh` instead of `git pull` — it sets up the `keepours` merge driver (auto-resolves `data/` conflicts by keeping local; the next pipeline run refreshes them anyway) and stops only for real conflicts in code or docs.
