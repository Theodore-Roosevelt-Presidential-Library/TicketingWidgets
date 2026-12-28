"""Run with: python -m unittest discover tests"""
import sys
import unittest
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
import site_hours  # noqa: E402

PAGE = """<html><head>
<script type="application/ld+json">{"@context":"https://schema.org","@graph":[{"@type":"Museum",
 "openingHoursSpecification":[
  {"@type":"OpeningHoursSpecification","description":"Winter museum hours",
   "dayOfWeek":["Wednesday","Thursday","Friday","Saturday","Sunday"],"opens":"09:00","closes":"16:00",
   "validFrom":"2026-12-01","validThrough":"2027-03-01"},
  {"@type":"OpeningHoursSpecification","description":"Winter restaurant hours",
   "dayOfWeek":["Saturday"],"opens":"09:00","closes":"16:00",
   "validFrom":"2026-12-01","validThrough":"2027-03-01"},
  {"@type":"OpeningHoursSpecification","description":"Spring museum weekday hours",
   "dayOfWeek":["Tuesday","Wednesday","Thursday","Friday"],"opens":"09:00","closes":"16:00",
   "validFrom":"2027-03-02","validThrough":"2027-05-17"},
  {"@type":"OpeningHoursSpecification","description":"Spring museum weekend hours",
   "dayOfWeek":["https://schema.org/Saturday","https://schema.org/Sunday"],"opens":"09:00","closes":"18:00",
   "validFrom":"2027-03-02","validThrough":"2027-05-17"}],
 "specialOpeningHoursSpecification":[
  {"@type":"OpeningHoursSpecification","name":"Christmas","opens":"00:00","closes":"00:00",
   "validFrom":"2027-12-25","validThrough":"2027-12-25"},
  {"@type":"OpeningHoursSpecification","description":"Holiday week","opens":"09:00","closes":"16:00",
   "validFrom":"2026-12-28","validThrough":"2026-12-29"}]}]}</script>
<script type="application/ld+json">{not json}</script></head></html>"""


class ParseSiteHours(unittest.TestCase):
    def setUp(self):
        self.h = site_hours.parse_site_hours(PAGE)

    def test_only_museum_hours_are_used(self):
        winter = self.h["weeklyClosures"][0]
        self.assertEqual(winter["label"], "Winter hours")
        self.assertEqual(winter["daysClosed"], ["Monday", "Tuesday"])

    def test_weekday_and_weekend_blocks_merge_into_one_season(self):
        spring = self.h["weeklyClosures"][1]
        self.assertEqual(spring["label"], "Spring hours")
        self.assertEqual(spring["daysClosed"], ["Monday"])
        self.assertEqual((spring["validFrom"], spring["validThrough"]), ("2027-03-02", "2027-05-17"))

    def test_special_dates_split_into_closed_and_open(self):
        self.assertEqual(self.h["holidays"], [{"date": "2027-12-25", "name": "Christmas"}])
        self.assertEqual([o["date"] for o in self.h["openDates"]], ["2026-12-28", "2026-12-29"])

    def test_page_without_hours_returns_none(self):
        self.assertIsNone(site_hours.parse_site_hours("<html><body>Hours</body></html>"))
        self.assertIsNone(site_hours.parse_site_hours(PAGE.replace("museum", "gallery")))


class ClosureReason(unittest.TestCase):
    def setUp(self):
        import os
        os.environ.setdefault("MOCK", "1")
        import fetch_availability as fa
        self.fa = fa
        h = site_hours.parse_site_hours(PAGE)
        self.closures = {
            "holidays": [{"date": "2026-12-25", "name": "Christmas"}] + h["holidays"],
            "openDates": h["openDates"],
            "siteWeeklyClosures": h["weeklyClosures"],
            # deliberately wrong fallback: must be ignored where the site has a season
            "weeklyClosures": [{"label": "Old", "daysClosed": ["Thursday"],
                                "validFrom": "2026-12-01", "validThrough": "2027-12-31"}],
        }

    def r(self, iso):
        return self.fa.closure_reason(date.fromisoformat(iso), self.closures)

    def test_precedence(self):
        self.assertIsNone(self.r("2026-12-28"))                       # open date beats closed Monday
        self.assertEqual(self.r("2026-12-25"), "Christmas")           # holiday
        self.assertIsNone(self.r("2026-12-31"))                       # Thursday: site says open
        self.assertEqual(self.r("2027-01-04"), "Closed Mondays (Winter hours)")
        self.assertIsNone(self.r("2027-03-02"))                       # Tuesday opens in spring
        self.assertEqual(self.r("2027-06-03"), "Closed Thursdays (Old)")  # site has no season: fallback

    def test_acme_open_dates(self):
        slots = {("2027-01-18", "09:00"): {"capacity": 125, "available": 123},
                 ("2027-01-18", "10:00"): {"capacity": 125, "available": 125},
                 ("2027-01-19", "09:00"): {"capacity": 0, "available": 0},
                 ("2026-12-01", "09:00"): {"capacity": 125, "available": 0}}
        self.assertEqual(self.fa.acme_open_dates(slots, "2026-12-28"),
                         {"2027-01-18": {"slots": 2, "capacity": 250, "sold": 2}})


if __name__ == "__main__":
    unittest.main()
