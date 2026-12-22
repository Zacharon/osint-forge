"""The first screen claims its records are real. These checks hold it to that."""

import json
import re
import unittest

from osint_forge.dashboard.build_usgs_day import FEED, OUTPUT, build_records, render

INDEX = OUTPUT.with_name("index.html")


class DashboardUsgsDayTests(unittest.TestCase):
    def test_shipped_records_match_a_fresh_replay_of_the_saved_feed(self):
        shipped = OUTPUT.read_text(encoding="utf-8").replace("\r\n", "\n")
        self.assertEqual(shipped, render(build_records()))

    def test_no_quake_from_the_saved_feed_is_missing_or_added(self):
        feed = json.loads(FEED.read_text(encoding="utf-8"))
        quakes = [f["properties"] for f in feed["features"]]
        self.assertEqual(
            sorted((r["magnitude"], r["sourceUrl"]) for r in build_records()),
            sorted((q["mag"], q["url"]) for q in quakes),
        )

    def test_page_states_the_count_and_that_the_day_is_not_live(self):
        page = " ".join(INDEX.read_text(encoding="utf-8").split())
        count = f'<b id="dayCount">{len(build_records())}</b>'
        self.assertIn(f"{count} earthquakes, saved on 12 October 2026", page)
        self.assertIn("replayed from a saved file and not live", page)
        self.assertIn("This case is made up.", page)

    def test_scripts_load_in_dependency_order(self):
        page = INDEX.read_text(encoding="utf-8")
        scripts = re.findall(r'<script src="([^"]+)"', page)
        self.assertEqual(scripts, ["app.js", "coastlines.js", "usgs-day.js", "lead.js"])


if __name__ == "__main__":
    unittest.main()
