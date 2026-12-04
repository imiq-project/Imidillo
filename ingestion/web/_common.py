"""
Shared helpers for the web crawlers (crawl_ovgu_web.py, crawl_studentenwerk.py):
identification, polite fetching, robots.txt, English-mirror detection, and the
JSON record store under ingestion/data/raw/web/<source>/.
"""
from __future__ import annotations

import email.utils
import hashlib
import json
import os
import random
import sys
import time
import urllib.robotparser
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import parse_qsl, urldefrag, urlencode, urlparse

import httpx

if sys.platform == "win32":   # like api.py: page URLs/titles must not crash a cp1252 console or log
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

# A site operator must be able to reach us. Point IMIDILLO_CRAWLER_CONTACT at a
# project mailbox; the default is the address the crawlers were written with.
CONTACT = os.environ.get("IMIDILLO_CRAWLER_CONTACT", "nandhish.rajappa@st.ovgu.de")
USER_AGENT = (f"Imidillo/1.0 (+https://www.imr.ovgu.de/niimo/en/IMIQ.html; "
              f"OVGU project IMIQ; contact: {CONTACT})")

BASE_DELAY_S = 2.5            # minimum pause between requests to a host
JITTER_S = (0.2, 0.8)         # added on top of every pause
REQUEST_TIMEOUT_S = 12.0
MAX_RETRY_AFTER_S = 300.0     # never park the crawl longer than this on one 429/503

OUT_ROOT = Path(__file__).resolve().parents[2] / "ingestion" / "data" / "raw" / "web"


def parse_retry_after(value: str | None, default: float) -> float:
    """Seconds to wait from a Retry-After header, which may be delta-seconds OR
    an HTTP-date (RFC 9110) — a bare int() crashed the whole crawl on a date.
    Clamped to [1, MAX_RETRY_AFTER_S]; `default` when absent or unparseable."""
    secs = default
    if value and value.strip():
        v = value.strip()
        try:
            secs = float(v)
        except ValueError:
            try:
                when = email.utils.parsedate_to_datetime(v)
                if when.tzinfo is None:
                    when = when.replace(tzinfo=timezone.utc)
                secs = (when - datetime.now(timezone.utc)).total_seconds()
            except (TypeError, ValueError, IndexError, OverflowError):
                secs = default
    return max(1.0, min(MAX_RETRY_AFTER_S, secs))


def polite_get(client: httpx.Client, url: str, delay: float) -> httpx.Response | None:
    """GET after `delay` + jitter; on 429/503 wait as the server asks (Retry-After)
    and retry, on network errors retry briefly. The 200 response, else None."""
    time.sleep(delay + random.uniform(*JITTER_S))
    max_retries = 2
    for attempt in range(max_retries + 1):
        try:
            resp = client.get(url, timeout=REQUEST_TIMEOUT_S)
        except httpx.RequestError as err:
            if attempt == max_retries:
                print(f"  [warn] fetch failed for {url}: {err}")
            time.sleep(2.0)
            continue
        if resp.status_code in (429, 503):
            if attempt == max_retries:
                break
            wait = parse_retry_after(resp.headers.get("Retry-After"), 15.0 * (attempt + 1))
            print(f"  [load-limited {resp.status_code}] sleeping {wait:.0f}s on {url}")
            time.sleep(wait)
            continue
        return resp if resp.status_code == 200 else None
    return None


def load_robots(client: httpx.Client, url: str) -> urllib.robotparser.RobotFileParser:
    """robots.txt for `url`'s host, failing CLOSED: 200 → parsed, 404 → allow
    all (nothing published), anything else or a network error → disallow all."""
    parsed = urlparse(url)
    robots_url = f"{parsed.scheme}://{parsed.netloc}/robots.txt"
    rp = urllib.robotparser.RobotFileParser()
    rp.set_url(robots_url)
    try:
        time.sleep(BASE_DELAY_S)
        resp = client.get(robots_url, timeout=REQUEST_TIMEOUT_S)
        if resp.status_code == 200:
            rp.parse(resp.text.splitlines())
        elif resp.status_code == 404:
            rp.allow_all = True
        else:
            print(f"  [warn] {robots_url} returned {resp.status_code} — failing closed (disallow_all)")
            rp.disallow_all = True
    except Exception as err:  # noqa: BLE001 — any failure means "not allowed"
        print(f"  [warn] failed to fetch {robots_url}: {err} — failing closed (disallow_all)")
        rp.disallow_all = True
    return rp


def host_delay(rp: urllib.robotparser.RobotFileParser) -> float:
    """BASE_DELAY_S, topped up to the host's Crawl-delay when it asks for more."""
    server = rp.crawl_delay(USER_AGENT) or rp.crawl_delay("*")
    return max(float(server), BASE_DELAY_S) if server else BASE_DELAY_S


def language_key(url: str) -> tuple[str, bool]:
    """(key a page shares with its English mirror, is_english).

    English copies live under an `en` path segment (/en/Studium.html,
    /fin/en/...) or a `?lang=en` query. The key drops both, so a German page
    and its mirror map to the same key and only the first one is crawled. (The
    old regex turned /en/Studium.html into //Studium.html — no mirror ever
    matched its original.)"""
    clean, _ = urldefrag(url)
    p = urlparse(clean)
    is_en = False
    query = parse_qsl(p.query, keep_blank_values=True)
    if any(k.lower() == "lang" and v.lower() == "en" for k, v in query):
        is_en = True
        p = p._replace(query=urlencode([(k, v) for k, v in query if k.lower() != "lang"]))
    segments = p.path.split("/")
    if "en" in segments:
        is_en = True
        p = p._replace(path="/".join(s for s in segments if s != "en") or "/")
    return p.geturl(), is_en


def now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def doc_path(out_dir: Path, url: str) -> Path:
    return out_dir / f"{hashlib.sha256(url.encode()).hexdigest()[:16]}.json"


def load_existing_hashes(out_dir: Path) -> dict[str, str]:
    """url -> content_hash of the records already on disk (change detection)."""
    hashes: dict[str, str] = {}
    for file_path in out_dir.glob("*.json"):
        try:
            data = json.loads(file_path.read_text(encoding="utf-8"))
            if "url" in data and "content_hash" in data:
                hashes[data["url"]] = data["content_hash"]
        except Exception:  # noqa: BLE001 — a corrupt record is just re-fetched
            continue
    return hashes


def save_record(out_dir: Path, url: str, text: str, existing: dict[str, str],
                **meta) -> str:
    """Write the page's record; "written" (new/changed) or "unchanged".

    `fetched_at` = when THIS content was first fetched; `last_seen` = the last
    run that found the page at all. An unchanged page only gets `last_seen`
    bumped (content_hash stays, so downstream re-embedding still keys on the
    hash), and a page whose last_seen stops advancing on full crawls has gone
    from the site — drop it rather than keep serving stale facts."""
    new_hash = hashlib.sha256(text.encode("utf-8")).hexdigest()
    path = doc_path(out_dir, url)
    stamp = now_iso()
    if existing.get(url) == new_hash and path.exists():
        try:
            doc = json.loads(path.read_text(encoding="utf-8"))
            doc["last_seen"] = stamp
            path.write_text(json.dumps(doc, ensure_ascii=False, indent=2), encoding="utf-8")
            return "unchanged"
        except Exception:  # noqa: BLE001 — rewrite the record below
            pass
    doc = {"url": url, **meta, "text": text, "content_hash": new_hash,
           "fetched_at": stamp, "last_seen": stamp}
    path.write_text(json.dumps(doc, ensure_ascii=False, indent=2), encoding="utf-8")
    existing[url] = new_hash
    return "written"
