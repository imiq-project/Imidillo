#!/usr/bin/env python3
"""
Polite, sitemap-driven content fetch for studentenwerk-magdeburg.de (dining,
housing, BAföG, counselling) into ingestion/data/raw/web/studentenwerk/ for a
later retrieval (RAG) index. Offline tooling — not part of the running app.

    python ingestion/web/crawl_studentenwerk.py --dry-run    # list targets, fetch only sitemaps
    python ingestion/web/crawl_studentenwerk.py              # fetch + store (350 pages max)

Safety & deduplication (shared helpers in _common.py):
  - Discovery strictly through the declared sitemaps (wp-sitemap.xml). Regular
    PAGES come first (services, opening hours), news POSTS after; media, user
    and taxonomy (tag/category archive) sitemaps are skipped.
  - English mirrors (/en/ paths, ?lang=en) are dropped when the German page exists.
  - robots.txt failing closed; Crawl-delay honoured; 429/503 back-off with
    Retry-After (seconds or HTTP-date).
  - Change detection: unchanged pages keep their record (only last_seen moves).

Note: the Mensa's DAILY menu does not belong here — the assistant reads it live
from FIWARE (entity Rest:MensaUni). Static dining info (locations, opening
hours, prices) is what this crawl is for.
"""

from __future__ import annotations

import argparse
import re
from pathlib import Path
from urllib.parse import urldefrag
from xml.etree import ElementTree as ET

import httpx
import trafilatura

from _common import (
    OUT_ROOT,
    USER_AGENT,
    host_delay,
    language_key,
    load_existing_hashes,
    load_robots,
    polite_get,
    save_record,
)

DOMAIN = "https://www.studentenwerk-magdeburg.de"
ROOT_SITEMAP = f"{DOMAIN}/wp-sitemap.xml"

MAX_PAGES = 350

OUT_DIR = OUT_ROOT / "studentenwerk"

# Common non-content assets and dynamic query traps
_JUNK_PATTERNS = [
    re.compile(r"\.(pdf|jpg|jpeg|png|gif|zip|docx?|xlsx?|pptx?|mp4|svg)$", re.IGNORECASE),
    re.compile(r"/search\b", re.IGNORECASE),
    re.compile(r"[?&](print|action|share)=", re.IGNORECASE),
]

# WordPress sub-sitemaps without page content: attachments, author pages, and
# taxonomy archives (lists of posts per tag/category).
_SKIP_SITEMAPS = ("media", "users", "author", "taxonomies")


def is_junk(url: str) -> bool:
    return any(pattern.search(url) for pattern in _JUNK_PATTERNS)


def extract_locs(xml_content: bytes) -> list[str]:
    try:
        root = ET.fromstring(xml_content)
    except ET.ParseError as e:
        print(f"  [warn] XML parsing failure: {e}")
        return []
    return [el.text.strip() for el in root.iter() if el.tag.endswith("loc") and el.text]


def _sitemap_rank(sitemap_url: str) -> int:
    """Pages (wp-sitemap-posts-page-N.xml) first, other post types after."""
    return 0 if "posts-page" in sitemap_url else 1


def discover_candidate_urls(client: httpx.Client, rp, delay: float, max_pages: int) -> list[str]:
    """Walk the sitemap index and its sub-sitemaps; apply robots, junk filters
    and the English-mirror dedup; return up to `max_pages` URLs, pages first."""
    print(f"Fetching root sitemap: {ROOT_SITEMAP}")
    root_resp = polite_get(client, ROOT_SITEMAP, delay)
    if not root_resp:
        print("  [error] Unable to retrieve sitemap index.")
        return []

    sub_sitemaps = [sm for sm in extract_locs(root_resp.content)
                    if sm.startswith(DOMAIN) and not any(s in sm for s in _SKIP_SITEMAPS)]
    sub_sitemaps.sort(key=_sitemap_rank)      # stable: keeps the declared order within a rank
    print(f"  Using {len(sub_sitemaps)} sub-sitemap(s)")

    # Pass 1: every content URL, in sitemap order (pages first).
    ordered: list[str] = []
    seen_raw: set[str] = set()
    for sm in sub_sitemaps:
        print(f"  Inspecting sub-sitemap: {sm}")
        sm_resp = polite_get(client, sm, delay)
        if not sm_resp:
            continue
        for u in extract_locs(sm_resp.content):
            clean_u, _ = urldefrag(u)
            if clean_u.startswith(DOMAIN) and not is_junk(clean_u) and clean_u not in seen_raw:
                seen_raw.add(clean_u)
                ordered.append(clean_u)
    print(f"  Discovered {len(ordered)} content URLs across sitemaps.")

    # Pass 2: robots + English-mirror dedup (the German page wins when listed).
    german_keys = {language_key(u)[0] for u in ordered if not language_key(u)[1]}
    final_urls: list[str] = []
    taken_keys: set[str] = set()
    for u in ordered:
        if len(final_urls) >= max_pages:
            break
        if not rp.can_fetch(USER_AGENT, u):
            continue
        key, is_en = language_key(u)
        if (is_en and key in german_keys) or key in taken_keys:
            continue
        taken_keys.add(key)
        final_urls.append(u)
    return final_urls


def main() -> None:
    parser = argparse.ArgumentParser(description="Polite sitemap-driven Studentenwerk Magdeburg fetch")
    parser.add_argument("--dry-run", action="store_true",
                        help="list the target URLs (only robots.txt and sitemaps are fetched), save nothing")
    parser.add_argument("--max-pages", type=int, default=MAX_PAGES,
                        help=f"page ceiling (default {MAX_PAGES})")
    args = parser.parse_args()

    headers = {
        "User-Agent": USER_AGENT,
        "Accept": "text/html,application/xhtml+xml,application/xml",
        "Accept-Language": "de,en-US;q=0.8,en;q=0.6",
    }

    with httpx.Client(headers=headers, follow_redirects=True) as client:
        rp = load_robots(client, DOMAIN)
        delay = host_delay(rp)
        print(f"Domain:        {DOMAIN}")
        print(f"User-Agent:    {USER_AGENT}")
        print(f"Pacing delay:  {delay:.1f}s base + jitter")
        print(f"Page ceiling:  {args.max_pages}\n")

        urls = discover_candidate_urls(client, rp, delay, args.max_pages)
        print(f"\nDiscovered {len(urls)} target URLs after deduplication and robots filtering.")

        if args.dry_run:
            print("\nDry run targets:")
            for u in urls:
                print(f"  {u}")
            return

        OUT_DIR.mkdir(parents=True, exist_ok=True)
        existing = load_existing_hashes(OUT_DIR)
        print(f"Loaded {len(existing)} existing records for change detection.\n")

        stats = {"written": 0, "unchanged": 0, "skipped": 0}
        for i, url in enumerate(urls, 1):
            print(f"[{i}/{len(urls)}] {url}")
            resp = polite_get(client, url, delay)
            if not resp or "text/html" not in resp.headers.get("content-type", ""):
                stats["skipped"] += 1
                continue
            final, _ = urldefrag(str(resp.url))
            if not final.startswith(DOMAIN):
                print(f"  [skip] redirected off-site: {final}")
                stats["skipped"] += 1
                continue

            text = trafilatura.extract(resp.text, include_tables=True, favor_recall=True)
            if not text or len(text.strip()) < 40:
                print(f"  [skip] low content density: {final}")
                stats["skipped"] += 1
                continue
            stats[save_record(OUT_DIR, final, text, existing, target_area="studentenwerk")] += 1

        print(f"\nDone. Written: {stats['written']} | Unchanged: {stats['unchanged']} | "
              f"Skipped: {stats['skipped']} | stored in {Path(OUT_DIR)}")


if __name__ == "__main__":
    main()
