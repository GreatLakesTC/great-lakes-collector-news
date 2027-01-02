import io
import json
import unittest
import xml.etree.ElementTree as ET
from contextlib import redirect_stdout
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from scripts import fetch_fantasy


NOW = datetime(2027, 1, 2, 6, 3, tzinfo=timezone.utc)
NFL = "Fantasy NFL"
NBA = "Fantasy NBA"
MLB = "Fantasy MLB"
NFL_RSS = fetch_fantasy.FEEDS[NFL][1][1]
EDITORIAL_RSS = fetch_fantasy.FEEDS[NFL][0][1]


def player_report(player_id, title, hours=20, url=None):
    return {
        "title": title,
        "url": url or f"https://www.rotowire.com//football/player/player-{player_id}",
        "description": "",
        "published": NOW - timedelta(hours=hours),
    }


def article(title, url, hours=24):
    return {
        "title": title,
        "url": url,
        "description": "Fantasy rankings and lineup advice",
        "published": NOW - timedelta(hours=hours),
    }


def rss(reports):
    root = ET.Element("rss")
    channel = ET.SubElement(root, "channel")
    for report in reports:
        item = ET.SubElement(channel, "item")
        ET.SubElement(item, "title").text = report["title"]
        ET.SubElement(item, "link").text = report["url"]
        ET.SubElement(item, "description").text = report["description"]
        ET.SubElement(item, "pubDate").text = format_datetime(report["published"])
    return root


class FantasyRetentionTests(unittest.TestCase):
    def setUp(self):
        scratch = Path(self.enterContext(TemporaryDirectory()))
        self.output = scratch / "docs" / "fantasy-news.json"
        self.enterContext(redirect_stdout(io.StringIO()))
        self.feeds = {}

        def read_feed(url):
            reports = self.feeds.get(url, [])
            if isinstance(reports, Exception):
                raise reports
            return rss(reports)

        self.enterContext(patch.object(fetch_fantasy, "read_feed", side_effect=read_feed))

    def refresh(self, now=NOW):
        with (
            patch.object(fetch_fantasy, "OUTPUT", self.output),
            patch.object(fetch_fantasy, "datetime", wraps=datetime) as clock,
        ):
            clock.now.return_value = now
            fetch_fantasy.main()
        return json.loads(self.output.read_text(encoding="utf-8"))

    def test_previous_five_survive_an_older_rss_batch_through_main(self):
        previous_titles = [
            "Jahmyr Gibbs: Practicing Friday",
            "Dalton Kincaid: Questionable for Week 17",
            "Denzel Boston: No injury designation",
            "DJ Moore: Won't play Sunday",
            "Kyle Pitts: Ready for Week 17",
        ]
        self.feeds[NFL_RSS] = [
            player_report(player_id, title)
            for player_id, title in enumerate(previous_titles, 1)
        ]
        self.feeds[EDITORIAL_RSS] = [
            article(f"Fantasy rankings {i}", f"https://example.org/article-{i}")
            for i in range(10)
        ]
        self.refresh(NOW - timedelta(hours=10))

        older_titles = [f"Player {i}: Week 17 update" for i in range(6, 11)]
        self.feeds[NFL_RSS] = [
            player_report(player_id, title, hours=28)
            for player_id, title in enumerate(older_titles, 6)
        ]
        result = self.refresh()
        titles = [item["title"] for item in result["articles"]]

        self.assertEqual(result["count"], 20)
        self.assertEqual(result["counts"], {NFL: 20, NBA: 0, MLB: 0})
        self.assertTrue(set(previous_titles + older_titles).issubset(titles))
        self.assertLess(
            max(titles.index(title) for title in previous_titles),
            min(titles.index(title) for title in older_titles),
        )
        self.assertEqual(self.refresh()["articles"], result["articles"])

    def test_nfl_cap_keeps_newest_articles_after_merging_with_previous(self):
        previous = [
            player_report(i, f"Previous report {i}", hours=10 + i)
            for i in range(1, 11)
        ]
        self.feeds[NFL_RSS] = previous
        self.refresh(NOW - timedelta(hours=8))

        current = [
            player_report(i, f"Current report {i}", hours=1)
            for i in range(11, 23)
        ]
        self.feeds[NFL_RSS] = current
        result = self.refresh()
        self.assertEqual(result["counts"], {NFL: 20, NBA: 0, MLB: 0})
        self.assertEqual(
            [item["title"] for item in result["articles"]],
            [report["title"] for report in current + previous[:8]],
        )

    def test_newer_status_replaces_previous_and_stale_live_reports(self):
        self.feeds[NFL_RSS] = [player_report(42, "Player: Questionable", hours=12)]
        self.refresh(NOW - timedelta(hours=8))

        latest = player_report(
            42, "Player: Cleared for Sunday", hours=1,
            url="http://rotowire.com/football/player/corrected-name-42/?utm_source=rss#news",
        )
        self.feeds[NFL_RSS] = [player_report(42, "Player: Still questionable"), latest, latest]
        self.assertEqual([item["title"] for item in self.refresh()["articles"]],
                         [latest["title"]])

        self.feeds[NFL_RSS] = [player_report(42, "Player: Questionable", hours=12)]
        self.assertEqual([item["title"] for item in self.refresh()["articles"]],
                         [latest["title"]])

    def test_same_timestamp_prefers_fresh_correction(self):
        self.feeds[NFL_RSS] = [player_report(42, "Player: Questionable")]
        self.refresh(NOW - timedelta(hours=8))

        self.feeds[NFL_RSS] = [player_report(42, "Player: Active")]
        result = self.refresh()
        self.assertEqual([item["title"] for item in result["articles"]], ["Player: Active"])

    def test_player_reports_expire_from_original_publication_even_if_refetched(self):
        expired = player_report(1, "Player One: Out", hours=72)
        recent = player_report(2, "Player Two: Out", hours=71)
        self.feeds[NFL_RSS] = [expired, recent]
        self.refresh(NOW - timedelta(hours=10))

        result = self.refresh()
        self.assertEqual([item["title"] for item in result["articles"]], [recent["title"]])
        self.assertEqual(result["articles"][0]["published"], recent["published"].isoformat())
        self.assertEqual(self.refresh(NOW + timedelta(hours=1))["articles"], [])

    def test_preserves_ten_day_editorial_window_and_other_sports_refresh_rules(self):
        good = article("Fantasy lineup advice", "https://example.org/good", hours=24 * 9)
        old = article("Fantasy rankings", "https://example.org/old", hours=24 * 10 + 1)
        self.feeds[EDITORIAL_RSS] = [good, old]
        self.feeds[fetch_fantasy.FEEDS[NBA][0][1]] = [
            article("Fantasy lineup", "https://www.rotowire.com//basketball/player/player-42")
        ]
        self.assertEqual(self.refresh()["counts"], {NFL: 1, NBA: 1, MLB: 0})

        self.feeds.clear()
        self.assertEqual(self.refresh()["counts"], {NFL: 0, NBA: 0, MLB: 0})

    def test_overlapping_article_urls_deduplicate_before_all_sport_caps(self):
        for sport in (NFL, NBA, MLB):
            source_url = fetch_fantasy.FEEDS[sport][0][1]
            self.feeds[source_url] = [
                article(f"{sport} story {i}", f"https://example.org/{sport[-3:]}/story-{i}")
                for i in range(21)
            ]
        self.feeds[EDITORIAL_RSS].insert(0, article(
            "Older duplicate", "http://EXAMPLE.ORG/NFL/story-0/?UTM_SOURCE=rss#top", hours=25,
        ))
        result = self.refresh()
        self.assertEqual(result["counts"], {NFL: 20, NBA: 20, MLB: 20})
        self.assertEqual(result["count"], 60)
        titles = [item["title"] for item in result["articles"]]
        self.assertIn("Fantasy NFL story 0", titles)
        self.assertIn("Fantasy NFL story 19", titles)
        self.assertNotIn("Older duplicate", titles)
        self.assertNotIn("Fantasy NFL story 20", titles)

    def test_editorial_urls_keep_distinct_article_ids_and_exclusions(self):
        self.feeds[EDITORIAL_RSS] = [
            article("Fantasy story one", "https://example.org/story?id=1"),
            article("Fantasy story two", "https://example.org/story?id=2"),
            article("Fantasy promo code", "https://example.org/promo"),
        ]
        self.feeds[NFL_RSS] = [player_report(42, "Player: Promo code")]
        titles = [item["title"] for item in self.refresh()["articles"]]
        self.assertEqual(titles, ["Fantasy story one", "Fantasy story two"])

    def test_fetch_failure_uses_previous_player_reports_until_expired(self):
        self.feeds[NFL_RSS] = [player_report(42, "Player: Questionable")]
        self.refresh(NOW - timedelta(hours=8))
        self.feeds[NFL_RSS] = OSError("RSS unavailable")
        self.assertEqual(self.refresh()["counts"][NFL], 1)
        self.assertEqual(self.refresh(NOW + timedelta(hours=52))["counts"][NFL], 0)

    def test_malformed_previous_snapshot_does_not_block_fresh_items(self):
        self.output.parent.mkdir()
        self.feeds[NFL_RSS] = [player_report(42, "Player: Out")]
        for bad_json in ("{", "[]", '{"articles": [null, {"timestamp": "bad"}]}'):
            with self.subTest(previous=bad_json):
                self.output.write_text(bad_json, encoding="utf-8")
                self.assertEqual(self.refresh()["counts"][NFL], 1)


if __name__ == "__main__":
    unittest.main()
