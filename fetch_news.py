#!/usr/bin/env python3
"""Collects headlines from each outlet's news feed and writes news.json.
Uses only the Python standard library, so nothing needs installing."""

import html
import json
import os
import re
import sys
import urllib.request
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from urllib.parse import urljoin

HOURS_KEPT = 24
SUMMARY_LENGTH = 280
# Most stories shown for an outlet (newest first). Outlets not listed have no limit.
LIMITS = {"The Hindu": 30}

# (outlet, region, feed addresses). To remove an outlet, delete its line.
SOURCES = [
    ("BBC", "UK", ["https://feeds.bbci.co.uk/news/uk/rss.xml",
                   "https://feeds.bbci.co.uk/news/world/rss.xml"]),
    ("Guardian", "UK", ["https://www.theguardian.com/uk-news/rss",
                        "https://www.theguardian.com/world/rss"]),
    ("Sky News", "UK", ["https://feeds.skynews.com/feeds/rss/uk.xml",
                        "https://feeds.skynews.com/feeds/rss/world.xml"]),
    ("France 24", "Europe", ["https://www.france24.com/en/rss"]),
    ("Deutsche Welle", "Europe", ["https://rss.dw.com/rdf/rss-en-top"]),
    ("Euronews", "Europe", ["https://www.euronews.com/rss"]),
    ("NPR", "United States", ["https://feeds.npr.org/1004/rss.xml"]),
    ("CBS News", "United States", ["https://www.cbsnews.com/latest/rss/world"]),
    ("Al Jazeera", "Middle East", ["https://www.aljazeera.com/xml/rss/all.xml"]),
    ("ABC Australia", "Asia-Pacific", ["https://www.abc.net.au/news/feed/104217382/rss.xml"]),
    ("The Hindu", "India", ["https://www.thehindu.com/news/national/feeder/default.rss",
                            "https://www.thehindu.com/news/international/feeder/default.rss"]),
    ("MercoPress", "South America", ["https://en.mercopress.com/rss/"]),
    ("CGTN", "China", ["https://www.cgtn.com/subscribe/rss/section/china.xml",
                       "https://www.cgtn.com/subscribe/rss/section/world.xml"]),
]

STATE_MEDIA = {"CGTN", "China Daily"}

# Stories whose web address contains one of these sections are left out.
SKIP = re.compile(r"/(sport|sports|football|cricket|entertainment|showbiz|celebrity|"
                  r"tv-and-radio|lifeandstyle|lifestyle)(/|-)", re.I)


def local(tag):
    return tag.rsplit("}", 1)[-1].lower()


def clean(text, limit=None):
    text = re.sub(r"<(script|style)[^>]*>.*?</\1>", " ", text or "", flags=re.S | re.I)
    text = html.unescape(re.sub(r"<[^>]+>", " ", text))
    text = re.sub(r"\s+", " ", text).strip()
    if limit and len(text) > limit:
        text = text[:limit].rsplit(" ", 1)[0].rstrip(" ,;:.") + "…"
    return text


def parse_date(value, default_zone):
    value = (value or "").strip()
    if not value:
        return None
    try:
        when = parsedate_to_datetime(value)
    except (TypeError, ValueError):
        try:
            when = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=default_zone)
    return when.astimezone(timezone.utc)


def find_picture(node, link):
    """Returns the address of the story's picture, if the feed gives one."""
    found = []  # (width, address)
    for child in node.iter():
        name = local(child.tag)
        kind = (child.get("type") or child.get("medium") or "").lower()
        address = child.get("url") or (child.get("href") if child.get("rel") == "enclosure" else None)
        media = "search.yahoo.com/mrss" in child.tag
        picture_type = kind.startswith("image")
        unlabelled = not kind and address and re.search(r"\.(jpe?g|png|webp|gif)(\?|$)", address, re.I)
        if address and ((media and name == "thumbnail")
                        or (media and name == "content" and (picture_type or not kind))
                        or (name in ("enclosure", "link") and (picture_type or unlabelled))):
            width = child.get("width") or ""
            found.append((int(width) if width.isdigit() else 0, address))
    if found:
        # The smallest picture at least 300 pixels wide, otherwise the widest.
        big = [f for f in found if f[0] >= 300]
        address = min(big)[1] if big else max(found, key=lambda f: f[0])[1]
    else:
        # Some feeds put the picture inside the story text instead.
        text = " ".join(c.text or "" for c in node
                        if local(c.tag) in ("description", "encoded", "summary", "content", "image"))
        match = re.search(r"""<img[^>]+?\ssrc=["']([^"']+)["']""", text, re.I)
        plain = next(((c.text or "").strip() for c in node if local(c.tag) == "image"), "")
        address = html.unescape(match.group(1)) if match else plain
    if not address or "<" in address:
        return ""
    address = urljoin(link, address.strip())
    if address.startswith("http://"):
        address = "https://" + address[7:]
    return address if address.startswith("https://") else ""


def parse_feed(data, outlet, region):
    root = ET.fromstring(data.strip())
    # Chinese feeds that give no time zone are assumed to use China time.
    zone = timezone(timedelta(hours=8)) if region == "China" else timezone.utc
    items = []
    for node in root.iter():
        if local(node.tag) not in ("item", "entry"):
            continue
        fields = {}
        for child in node:
            name = local(child.tag)
            value = (child.text or "").strip()
            if name == "link" and not value and child.get("rel", "alternate") == "alternate":
                value = child.get("href", "")
            if value and name not in fields:
                fields[name] = value
        link = fields.get("link", "").strip()
        link = re.sub(r"([?&])utm_[^&#]*&?", r"\1", link).rstrip("?&")
        title = clean(fields.get("title"))
        when = parse_date(fields.get("pubdate") or fields.get("date")
                          or fields.get("published") or fields.get("updated"), zone)
        if not (title and when and link.startswith(("http://", "https://"))):
            continue
        if SKIP.search(link):
            continue
        items.append({
            "time": when.isoformat(),
            "source": outlet,
            "region": region,
            "title": title,
            "summary": clean(fields.get("description") or fields.get("summary"), SUMMARY_LENGTH),
            "link": link,
            "image": find_picture(node, link),
        })
    return items


def download(url):
    request = urllib.request.Request(url, headers={
        "User-Agent": "Mozilla/5.0 (compatible; PersonalNewsReader/1.0)",
        "Accept": "application/rss+xml, application/xml, text/xml, */*",
    })
    with urllib.request.urlopen(request, timeout=30) as response:
        return response.read(5_000_000)


def collect(source):
    outlet, region, urls = source
    items, errors = [], []
    for url in urls:
        try:
            items += parse_feed(download(url), outlet, region)
        except Exception as error:  # one broken feed must not stop the others
            errors.append(f"{url}: {type(error).__name__}: {error}"[:200])
    return outlet, items, errors


def build(results, previous, now):
    oldest = (now - timedelta(hours=HOURS_KEPT)).isoformat()
    newest = (now + timedelta(minutes=15)).isoformat()
    known = {s[0] for s in SOURCES}
    merged, status = {}, []
    for item in previous:
        if item.get("source") in known:
            merged[item["link"]] = item
    for outlet, items, errors in results:
        for item in items:
            merged[item["link"]] = item
        status.append({
            "source": outlet,
            "read": len(items),
            "pictures": sum(1 for i in items if i.get("image")),
            "newest": max((i["time"] for i in items), default=None),
            "errors": errors,
        })
    kept = [i for i in merged.values() if oldest <= i["time"] <= newest]
    kept.sort(key=lambda i: i["time"], reverse=True)
    counts, limited = {}, []
    for item in kept:
        name = item["source"]
        counts[name] = counts.get(name, 0) + 1
        if name not in LIMITS or counts[name] <= LIMITS[name]:
            limited.append(item)
    kept = limited
    return {
        "updated": now.isoformat(),
        "stateMedia": sorted(STATE_MEDIA),
        "status": status,
        "items": kept,
    }


def main():
    try:
        with open("news.json", encoding="utf-8") as handle:
            previous = json.load(handle).get("items", [])
    except (OSError, ValueError):
        previous = []
    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(collect, SOURCES))
    for outlet, items, errors in results:
        print(f"{outlet}: {len(items)} stories read")
        for error in errors:
            print(f"  PROBLEM {error}")
    if not any(items for _, items, _ in results):
        sys.exit("No feed could be read, so news.json was left unchanged.")
    data = build(results, previous, datetime.now(timezone.utc))
    with open("news.json.tmp", "w", encoding="utf-8") as handle:
        json.dump(data, handle, ensure_ascii=False, indent=1)
    os.replace("news.json.tmp", "news.json")
    print(f"Saved {len(data['items'])} stories from the last {HOURS_KEPT} hours.")


if __name__ == "__main__":
    main()
