#!/usr/bin/env python3
"""
Target-area priority crawler for OVGU (*.ovgu.de & *.uni-magdeburg.de).

Collects the main text of university pages (study programmes, services,
library, faculties) as JSON records in ingestion/data/raw/web/ovgu/ for a
later retrieval (RAG) index. Offline tooling — not part of the running app.

    python ingestion/web/crawl_ovgu_web.py --dry-run           # discover only, write nothing
    python ingestion/web/crawl_ovgu_web.py --max-pages 2000    # production-size run

Safety & etiquette (shared helpers in _common.py):
  - robots.txt per host, failing closed (network error / 5xx → disallow all).
  - 2.5 s + jitter between requests, topped up to a host's Crawl-delay;
    429/503 back-off honouring Retry-After (seconds or HTTP-date).
  - Hard page ceiling (--max-pages). Area quotas are scaled down to it
    proportionally, so every area gets its share — before, the first areas
    used up a 350-page ceiling and no faculty was ever crawled.
  - Change detection: unchanged pages keep their record (only last_seen moves).
"""

from __future__ import annotations

import argparse
import heapq
import itertools
import re
from pathlib import Path
from urllib.parse import parse_qsl, urldefrag, urlencode, urljoin, urlparse

import httpx
import trafilatura
from bs4 import BeautifulSoup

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

MAX_DEPTH = 3              # hops from a seed: wide and shallow
MAX_LINKS_PER_PAGE = 15    # cap fan-out from hub pages / mega-menus
GLOBAL_MAX_PAGES = 350     # default ceiling (a smoke-test size; ~2000 for full coverage)

TARGET_AREAS = {
    "central_academics": {
        "seeds": [
            "https://www.ovgu.de/studium/",
            "https://www.ovgu.de/studiengaenge.html",
            "https://www.ovgu.de/International.html",
            "https://www.ovgu.de/Fakultaeten.html",
            "https://www.ovgu.de/weiterbildungen.html",
            "https://www.ovgu.de/forschung.html",
            "https://www.ovgu.de/karriere.html",
        ],
        "quota": 200,
    },
    "student_services": {
        "seeds": [
            "https://www.ovgu.de/studierendensekretariat.html",
            "https://www.urz.ovgu.de/",          # IT Service Center (WLAN, email, accounts)
            "https://www.spoz.ovgu.de/",         # Sports center
            "https://www.sprz.ovgu.de/",         # Language center
        ],
        "quota": 100,
    },
    "library": {
        "seeds": [
            "https://www.ub.ovgu.de/",
            "https://www.ub.ovgu.de/Service.html",
            "https://www.ub.ovgu.de/Publizieren+_+Open+Access.html",
            "https://www.ub.ovgu.de/A_Z.html",
        ],
        "quota": 100,
    },
    "fmb": {
        "seeds": [
            "https://www.fmb.ovgu.de/",   # Mechanical Engineering
            "https://www.fmb.ovgu.de/Studium+und+Karriere.html",
        ],
        "quota": 100,
    },
    "fvst": {
        "seeds": [
            "https://www.fvst.ovgu.de/",  # Process & Systems Engineering
            "https://www.vst.ovgu.de/Vor+dem+Studium.html",
        ],
        "quota": 100,
    },
    "feit": {
        "seeds": [
            "https://www.eit.ovgu.de/",   # Electrical Eng & IT
            "https://www.eit.ovgu.de/Studium.html",
        ],
        "quota": 100,
    },
    "fin": {
        "seeds": [
            "https://www.fin.ovgu.de/",   # Computer Science (FIN)
            "https://www.fin.ovgu.de/Studium.html",
        ],
        "quota": 100,
    },
    "math": {
        "seeds": [
            "https://www.math.ovgu.de/",  # Mathematics
            "https://math.ovgu.de/Studium.html",
        ],
        "quota": 100,
    },
    "fnw": {
        "seeds": [
            "https://www.fnw.ovgu.de/",   # Natural Sciences
            "https://www.fnw.ovgu.de/Studium.html",
        ],
        "quota": 100,
    },
    "med": {
        "seeds": [
            "https://www.med.ovgu.de/Institute.html",   # Medicine
        ],
        "quota": 200,
    },
    "fhw": {
        "seeds": [
            "https://www.hw.ovgu.de/",    # Humanities, Social Sciences & Education
            "https://hw.ovgu.de/Studium+und+Lehre.html",
        ],
        "quota": 100,
    },
    "fww": {
        "seeds": [
            "https://www.fww.ovgu.de/",   # Economics & Management
            "https://www.fww.ovgu.de/Studium.html",
        ],
        "quota": 100,
    },
}

ROBOTS_DISALLOW_PREFIXES = (
    "/bin/", "/kerb/", "/lib/", "/setup/", "/site/", "/var/",
    "/web/ig-ovgu/", "/typo3/", "/calendar/", "/events/", "/Weimann-karte-15100.html"
)

_JUNK_PATTERNS = [
    re.compile(r"\.(pdf|jpg|jpeg|png|gif|zip|docx?|xlsx?|pptx?|mp4|svg|tar|gz|bz2)$", re.IGNORECASE),
    re.compile(r"/search\b", re.IGNORECASE),
    re.compile(r"[?&](print|action|do|tx_[a-z0-9_]+%5Baction%5D|date|month|year)=", re.IGNORECASE),
]

ALLOWED_QUERY_PARAMS = {"id", "page_id"}

OUT_DIR = OUT_ROOT / "ovgu"


def is_ovgu_host(netloc: str) -> bool:
    """Restricts crawls strictly to *.ovgu.de and *.uni-magdeburg.de."""
    host = netloc.split(":")[0].lower()
    return host == "ovgu.de" or host.endswith(".ovgu.de") or \
           host == "uni-magdeburg.de" or host.endswith(".uni-magdeburg.de")


def is_junk(url: str) -> bool:
    path = urlparse(url).path
    if any(path.startswith(prefix) for prefix in ROBOTS_DISALLOW_PREFIXES):
        return True
    return any(pattern.search(url) for pattern in _JUNK_PATTERNS)


def score_url(url: str, depth: int) -> int:
    """Heap priority (lower = sooner): shallow, study/service pages first, news last."""
    score = 100 - (depth * 15)
    u = url.lower()
    high_value_terms = [
        "studium", "studiengang", "ordnung", "pruefung", "modul", "fakultaet",
        "service", "ausleihe", "katalog", "beratung", "international", "contact"
    ]
    if any(term in u for term in high_value_terms):
        score += 35
    low_value_terms = ["presse", "news", "archiv", "aktuelles", "blog", "veranstaltung", "feier"]
    if any(term in u for term in low_value_terms):
        score -= 40
    return -score


def clean_and_canonicalize(base_url: str, raw_target: str) -> str | None:
    """Absolute, fragment-free URL on an OVGU host with only id/page_id kept, else None."""
    abs_url = urljoin(base_url, raw_target.strip())
    clean_url, _ = urldefrag(abs_url)
    parsed = urlparse(clean_url)
    if parsed.scheme not in ("http", "https") or not is_ovgu_host(parsed.netloc):
        return None
    if parsed.query:
        kept = [(k, v) for k, v in parse_qsl(parsed.query) if k.lower() in ALLOWED_QUERY_PARAMS]
        clean_url = parsed._replace(query=urlencode(kept)).geturl()
    return clean_url


def extract_links(base_url: str, html: str) -> list[str]:
    links = []
    soup = BeautifulSoup(html, "html.parser")
    for tag in soup.find_all("a", href=True):
        clean_url = clean_and_canonicalize(base_url, tag["href"])
        if clean_url:
            links.append(clean_url)
    return links


def area_budgets(max_pages: int) -> dict[str, int]:
    """Each area's page budget: its quota, scaled down proportionally when the
    quotas add up to more than `max_pages` (350 of 1,400 → a quarter each)."""
    total = sum(c["quota"] for c in TARGET_AREAS.values())
    scale = min(1.0, max_pages / total)
    return {name: max(1, int(c["quota"] * scale)) for name, c in TARGET_AREAS.items()}


class Crawl:
    """State shared across areas: visited URLs, language keys already fetched,
    robots parsers per host, change-detection hashes and the global counter."""

    def __init__(self, client: httpx.Client, max_pages: int, dry_run: bool):
        self.client = client
        self.max_pages = max_pages
        self.dry_run = dry_run
        self.visited: set[str] = set()
        self.enqueued: set[str] = set()
        self.fetched_keys: set[str] = set()
        self.robots: dict[str, object] = {}
        self.existing = {} if dry_run else load_existing_hashes(OUT_DIR)
        self.pages = 0
        self.stats = {"written": 0, "unchanged": 0, "thin": 0}

    def robots_for(self, url: str):
        p = urlparse(url)
        host = f"{p.scheme}://{p.netloc}"
        if host not in self.robots:
            self.robots[host] = load_robots(self.client, url)
        return self.robots[host]

    def crawl_area(self, area: str, seeds: list[str], budget: int) -> None:
        counter = itertools.count()
        heap: list[tuple[int, int, str, int]] = []
        for s in seeds:
            seed = clean_and_canonicalize(s, "")
            if seed and seed not in self.visited:
                heapq.heappush(heap, (score_url(seed, 0), next(counter), seed, 0))
                self.enqueued.add(seed)

        saved = 0
        print(f"\n--- Area: {area.upper()} (budget {budget} | global {self.pages}/{self.max_pages}) ---")
        while heap and saved < budget:
            if self.pages >= self.max_pages:
                print(f"\n[!] Global ceiling of {self.max_pages} pages hit — stopping.")
                return
            _, _, url, depth = heapq.heappop(heap)
            if url in self.visited:
                continue
            self.visited.add(url)
            key, _ = language_key(url)
            if is_junk(url) or key in self.fetched_keys:
                continue    # junk, or this page's German/English twin is already in
            rp = self.robots_for(url)
            if not rp.can_fetch(USER_AGENT, url):
                continue

            resp = polite_get(self.client, url, host_delay(rp))
            if not resp or "text/html" not in resp.headers.get("content-type", ""):
                continue

            # A redirect decides what was actually fetched: store and resolve
            # links against the FINAL URL, and drop anything that left OVGU
            # or that robots.txt of the final host forbids.
            final = clean_and_canonicalize(str(resp.url), "")
            if final is None:
                continue
            if final != url:
                final_key, _ = language_key(final)
                if final in self.visited or final_key in self.fetched_keys:
                    continue
                self.visited.add(final)
                if not self.robots_for(final).can_fetch(USER_AGENT, final):
                    continue
                key = final_key
            self.fetched_keys.add(key)

            saved += 1
            self.pages += 1
            print(f"[{self.pages}/{self.max_pages}] (area {saved}/{budget}) (depth {depth}) {final}")

            if not self.dry_run:
                text = trafilatura.extract(resp.text, include_tables=True, favor_recall=True)
                if text and len(text.strip()) >= 40:
                    self.stats[save_record(OUT_DIR, final, text, self.existing, target_area=area)] += 1
                else:
                    self.stats["thin"] += 1

            if depth < MAX_DEPTH:
                candidates = []
                for link in extract_links(final, resp.text):
                    if link in self.visited or link in self.enqueued:
                        continue
                    base, is_en = language_key(link)
                    if is_en and (base in self.visited or base in self.enqueued or base in self.fetched_keys):
                        continue
                    candidates.append(link)
                for link in sorted(candidates, key=lambda l: score_url(l, depth + 1))[:MAX_LINKS_PER_PAGE]:
                    heapq.heappush(heap, (score_url(link, depth + 1), next(counter), link, depth + 1))
                    self.enqueued.add(link)


def main() -> None:
    parser = argparse.ArgumentParser(description="Polite multi-area OVGU crawler")
    parser.add_argument("--dry-run", action="store_true",
                        help="discover and list pages without saving anything (pages are still "
                             "downloaded — their links are how the crawl finds the next ones)")
    parser.add_argument("--max-pages", type=int, default=GLOBAL_MAX_PAGES,
                        help=f"global page ceiling (default {GLOBAL_MAX_PAGES}; ~2000 for full coverage)")
    args = parser.parse_args()

    headers = {
        "User-Agent": USER_AGENT,
        "Accept": "text/html,application/xhtml+xml",
        "Accept-Language": "de,en-US;q=0.8,en;q=0.6",
    }
    if not args.dry_run:
        OUT_DIR.mkdir(parents=True, exist_ok=True)

    budgets = area_budgets(args.max_pages)
    with httpx.Client(headers=headers, follow_redirects=True) as client:
        crawl = Crawl(client, args.max_pages, args.dry_run)
        print(f"User-Agent: {USER_AGENT}")
        print(f"Loaded {len(crawl.existing)} existing records for change detection.")
        for area, config in TARGET_AREAS.items():
            if crawl.pages >= args.max_pages:
                break
            crawl.crawl_area(area, config["seeds"], budgets[area])

    print(f"\nDone. Pages fetched: {crawl.pages}" + ("" if args.dry_run else
          f" | written: {crawl.stats['written']} | unchanged: {crawl.stats['unchanged']}"
          f" | too little text: {crawl.stats['thin']} | stored in {Path(OUT_DIR)}"))


if __name__ == "__main__":
    main()
