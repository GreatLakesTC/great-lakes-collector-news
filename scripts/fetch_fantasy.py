
import json
import re
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timezone, timedelta
from email.utils import parsedate_to_datetime
from pathlib import Path
from urllib.parse import parse_qsl, urlsplit

FEEDS = {
    "Fantasy NFL": [
        ("FantasyPros", "https://www.fantasypros.com/content/nfl/feed/"),
        ("RotoWire", "https://www.rotowire.com/rss/news.php?sport=NFL"),
    ],
    "Fantasy NBA": [
        ("RotoWire", "https://www.rotowire.com/rss/news.php?sport=NBA"),
    ],
    "Fantasy MLB": [
        ("RotoWire", "https://www.rotowire.com/rss/news.php?sport=MLB"),
    ],
}

KEYWORDS = [
    "fantasy", "start", "sit", "waiver", "pickup",
    "sleeper", "breakout", "injury", "injured",
    "questionable", "doubtful", "ruled out",
    "out for", "return", "practice", "limited",
    "inactive", "available", "lineup",
    "starting", "starter", "bench", "rotation",
    "minutes", "workload", "role", "targets",
    "touches", "snaps", "receptions",
    "rushing", "passing", "touchdown",
    "rebound", "assist", "points",
    "home run", "strikeout", "promotion",
    "called up", "closer", "save", "ranking",
    "projection", "trade", "depth chart",
    "rest", "day-to-day", "hamstring",
    "ankle", "knee", "shoulder"
]

EXCLUSIONS = [
    "promo code", "bonus bets", "sportsbook",
    "betting odds", "best bets", "parlay",
    "kalshi", "prediction market",
    "gambling", "casino"
]

MAX_AGE_DAYS = 10
MAX_PER_SPORT = 20
NFL_PLAYER_MAX_AGE = timedelta(hours=72)
OUTPUT = Path("docs/fantasy-news.json")

ROTOWIRE_NFL_PROFILE = re.compile(r"^/+football/player/[^/]+-(\d+)/?$")
TRACKING_PARAMS = {"fbclid", "gclid"}


def clean_text(value):
    import html

    text = value or ""

    # Decode HTML entities, including nested encodings
    for _ in range(3):
        decoded = html.unescape(text)
        if decoded == text:
            break
        text = decoded

    # Remove HTML tags
    text = re.sub(r"<[^>]+>", " ", text)

    # Normalize whitespace
    text = re.sub(r"\s+", " ", text).strip()

    return text



def read_feed(url):
    request = urllib.request.Request(
        url,
        headers={
            "User-Agent": "GreatLakesCollectorNews/1.0",
            "Accept": "application/rss+xml, application/xml, text/xml"
        }
    )
    with urllib.request.urlopen(request, timeout=20) as response:
        return ET.fromstring(response.read())


def get_date(item):
    raw = item.findtext("pubDate") or ""
    if not raw:
        return None

    try:
        dt = parsedate_to_datetime(raw)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except (TypeError, ValueError):
        return None


def article_key(link):
    try:
        url = urlsplit(link)
    except ValueError:
        return None
    if url.scheme not in ("http", "https") or not url.hostname:
        return None

    # RotoWire links every update for a player to the same profile.
    if url.hostname in ("rotowire.com", "www.rotowire.com"):
        profile = ROTOWIRE_NFL_PROFILE.fullmatch(url.path)
        if profile:
            return ("nfl-player", profile[1])

    query = tuple(sorted(
        (name, value) for name, value in parse_qsl(url.query, keep_blank_values=True)
        if not name.lower().startswith("utm_") and name.lower() not in TRACKING_PARAMS
    ))
    return ("article", url.netloc.lower(), url.path.rstrip("/"), query)


def is_nfl_player_report(sport, source, key):
    return sport == "Fantasy NFL" and source == "RotoWire" and key[0] == "nfl-player"


def previous_player_reports(output):
    try:
        previous = json.loads(output.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        print(f"Could not read previous fantasy news from {output}: {exc}")
        return

    articles = previous.get("articles") if isinstance(previous, dict) else None
    if not isinstance(articles, list):
        print(f"Previous fantasy news in {output} has no article list")
        return

    for article in articles:
        if not isinstance(article, dict) or type(article.get("timestamp")) is not int:
            continue
        if not all(isinstance(article.get(field), str) for field in (
            "title", "url", "source", "sport", "published", "summary"
        )):
            continue
        key = article_key(article["url"])
        if article["title"] and key and is_nfl_player_report(
            article["sport"], article["source"], key
        ):
            yield key, article


def fetch_articles(now):
    cutoff = now - timedelta(days=MAX_AGE_DAYS)

    for sport, sources in FEEDS.items():
        for source_name, url in sources:
            try:
                root = read_feed(url)
                source_count = 0

                for item in root.findall(".//item"):
                    title = clean_text(item.findtext("title"))
                    link = (item.findtext("link") or "").strip()
                    description = clean_text(item.findtext("description"))
                    key = article_key(link)

                    if not title or key is None:
                        continue

                    published = get_date(item)
                    if published is None or published < cutoff:
                        continue

                    search_text = (title + " " + description).lower()
                    if any(word in search_text for word in EXCLUSIONS):
                        continue

                    # An availability update can be as short as "Cleared for Sunday".
                    if not is_nfl_player_report(sport, source_name, key) and not any(
                        word in search_text for word in KEYWORDS
                    ):
                        continue

                    yield key, {
                        "title": title,
                        "url": link,
                        "source": source_name,
                        "sport": sport,
                        "published": published.isoformat(),
                        "timestamp": int(published.timestamp()),
                        "summary": (
                            description[:197].rsplit(" ", 1)[0] + "..."
                            if len(description) > 200 else description
                        ),
                    }
                    source_count += 1

                print(f"{sport} / {source_name}: {source_count} candidates")

            except Exception as exc:
                print(f"Could not fetch {sport} / {source_name}: {exc}")


def collect(output=OUTPUT, *, now=None):
    now = datetime.now(timezone.utc) if now is None else now
    player_cutoff = int((now - NFL_PLAYER_MAX_AGE).timestamp())

    # Stable sort favors the current feed when publication times match.
    candidates = list(fetch_articles(now))
    candidates.extend(previous_player_reports(output))
    candidates.sort(key=lambda entry: entry[1]["timestamp"], reverse=True)

    seen = set()
    counts = dict.fromkeys(FEEDS, 0)
    articles = []
    for key, article in candidates:
        sport = article["sport"]
        if is_nfl_player_report(sport, article["source"], key) and (
            article["timestamp"] <= player_cutoff
        ):
            continue
        if key in seen or counts[sport] >= MAX_PER_SPORT:
            continue

        seen.add(key)
        counts[sport] += 1
        articles.append(article)

    return {
        "updated_at": now.isoformat(),
        "count": len(articles),
        "counts": counts,
        "articles": articles
    }


def main():
    data = collect(OUTPUT)
    OUTPUT.parent.mkdir(parents=True, exist_ok=True)

    OUTPUT.write_text(
        json.dumps(data, indent=2, ensure_ascii=False),
        encoding="utf-8"
    )

    print(f"Saved {data['count']} fantasy articles to {OUTPUT}")


if __name__ == "__main__":
    main()
