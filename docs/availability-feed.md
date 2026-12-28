# Ticket availability feed

A public, machine-readable feed of General Admission availability at the Theodore Roosevelt Presidential Library. It is rebuilt from the ticketing system about every 15 minutes. No key is needed.

All times are Mountain Time (America/Denver).

## Files

| URL | What it holds |
| --- | --- |
| `https://ticketing.labs.trlibrary.com/data/availability.json` | Today and the next 7 days, slot by slot |
| `https://ticketing.labs.trlibrary.com/data/future.json` | Every later date on sale, one total per day |
| `https://ticketing.labs.trlibrary.com/data/closures.json` | Every closed date in the next 365 days, with the reason |

## availability.json

- `generatedAt`: when the feed was built. Treat data older than 90 minutes as stale.
- `today`: the current date at the Library.
- `ticketsUrl`: the tickets page, with prices and visit information.
- `checkout`: `url` and `eventId` for building a booking link (below).
- `bookingHorizon.lastDate`: the last date tickets are currently on sale.
- `days[]`: one entry per day.
  - `date`, `closed`, `closedReason`
  - `status`: `available`, `limited`, `selling_fast`, `sold_out`, `ended` or `closed`
  - `selloutRisk`: `low`, `medium`, `high`, `sold_out` or `none`, with a plain-language `riskNote`
  - `totalCapacity`, `totalSold`, `pctSold`
  - `firstAvailable` (label) and `firstAvailableIso`: the earliest entry time that can still be booked
  - `slots[]`: `time` (24-hour), `label`, `iso` (start time with offset), `capacity`, `sold`, `remaining`, `status` (`available`, `limited`, `sold_out`, `past`)

## future.json

`days` is keyed by date. Each has `capacity`, `sold`, `pct`, `slotCount`, `soldOutSlots` and `firstIso` (the earliest entry time with seats left). A date missing from this file and from `closures.json` is not on sale yet.

## Booking link for a specific day and time

```
{checkout.url}?eventId={checkout.eventId}&date={slot iso}
```

Example: `https://access.trlibrary.com/orders/613/tickets?eventId=699756534428678a27bde26f&date=2027-01-02T10:00:00-07:00`

The link opens checkout with that day and entry time selected. Use only slots whose `status` is `available` or `limited` and whose start time is still ahead. For anything else, send people to `ticketsUrl`.

## What this feed does not hold

Prices, ticket types, memberships, special programs and tours. Those are on trlibrary.com.
