from email.utils import parsedate_to_datetime
from xml.etree import ElementTree

from .links import canonical_link

FEED_PATH = "/feed/site-changes.xml"
CHECKPOINT = "change_feed:checkpoint"
PRIORITY_PREFIX = "change_feed:page:"


def _timestamp(value):
    date = parsedate_to_datetime(value)
    if date.tzinfo is None:
        raise ValueError("Feed timestamp lacks a timezone")
    return int(date.timestamp())


def parse_feed(body):
    channel = ElementTree.fromstring(body).find("channel")
    if channel is None:
        raise ValueError("RSS channel missing")
    built = _timestamp(channel.findtext("lastBuildDate"))
    entries = [(canonical_link(item.findtext("link")), _timestamp(item.findtext("pubDate")))
               for item in channel.findall("item")]
    if not entries or any(not link or edited > built for link, edited in entries):
        raise ValueError("Missing or inconsistent RSS items")
    return built, entries


def apply_feed(connection, body, now):
    built, entries = parse_feed(body)
    oldest = min(edited for _, edited in entries)
    row = connection.execute("SELECT value FROM meta WHERE key=?", (CHECKPOINT,)).fetchone()
    previous = int(row[0]) if row else None
    counts = dict(feed_items=len(entries), feed_oldest_at=oldest, feed_built_at=built,
                  feed_window_seconds=built - oldest, feed_promoted=0)
    if built < (previous or 0) or built > now + 300:
        return dict(counts, feed_status="invalid_build_time")
    if built == previous:
        return dict(counts, feed_status="same_snapshot")
    with connection:
        connection.execute("INSERT OR REPLACE INTO meta VALUES (?, ?)", (CHECKPOINT, str(built)))
        if previous is None or oldest > previous:
            return dict(counts, feed_status="no_baseline" if previous is None else "window_gap")
        changes = {}
        for link, edited in entries:
            if edited >= previous:
                changes[link] = max(edited, changes.get(link, edited))
        for link, edited in changes.items():
            updated = connection.execute("""UPDATE page SET next_check_at=?
                WHERE link=? AND fetch_status != 'gone'
                AND (last_fetched_at IS NULL OR last_fetched_at <= ?)""",
                (now, link, edited))
            if updated.rowcount:
                connection.execute("INSERT OR REPLACE INTO meta VALUES (?, '1')", (PRIORITY_PREFIX + link,))
                counts["feed_promoted"] += 1
    return dict(counts, feed_status="covered")
