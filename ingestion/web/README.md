# Web ingestion: OVGU & Studentenwerk Magdeburg

Polite, fault-tolerant crawlers that collect the main text of university and
student-services pages for the **IMIQ project (Imidillo assistant)** — the
raw material for a retrieval (RAG) index that lets the bot answer questions the
graph and sensors can't (library opening hours, study programmes, services).
Offline tooling like the rest of `ingestion/`; the running app doesn't import it.

| Script | Strategy | Covers |
| --- | --- | --- |
| `crawl_ovgu_web.py` | Priority-queue link crawl | `*.ovgu.de` / `*.uni-magdeburg.de`: central study pages, student services (URZ, SPOZ, SPRZ), library (`ub.ovgu.de`), the nine faculties |
| `crawl_studentenwerk.py` | Sitemap-driven fetch | `studentenwerk-magdeburg.de`: dining, housing, BAföG, counselling — strictly via `wp-sitemap.xml` |
| `_common.py` | Shared helpers | identification, polite fetching, robots.txt, English-mirror detection, the record store |

## Setup

```bash
pip install -r ingestion/web/requirements.txt
```

Set a contact for the User-Agent (site operators must be able to reach us —
ideally a project mailbox):

```bash
export IMIDILLO_CRAWLER_CONTACT="<project mailbox>"   # default: the author's address
```

## Running

```bash
# Discover only, save nothing
python ingestion/web/crawl_ovgu_web.py --dry-run
python ingestion/web/crawl_studentenwerk.py --dry-run

# Fetch and store
python ingestion/web/crawl_ovgu_web.py --max-pages 2000
python ingestion/web/crawl_studentenwerk.py
```

**Dry runs and server load.** The Studentenwerk dry run fetches only
`robots.txt` and the sitemaps. The OVGU dry run still downloads every page it
lists — following each page's links is how it finds the next ones — it just
skips extraction and saving. Use it to check seeds, scoring and filters, not to
spare the servers.

## Etiquette and safety

* **robots.txt, failing closed:** `404` = nothing published, crawl allowed;
  any other error status or a network failure = disallow everything on that host.
* **Pacing:** 2.5 s + 0.2–0.8 s jitter between requests (≈ 20 requests/minute),
  topped up to a host's `Crawl-delay` when it asks for more.
* **Back-off:** on `429`/`503` the crawler waits as `Retry-After` says — delta
  seconds or an HTTP-date — capped at 5 minutes, then retries (twice at most).
* **Scope:** OVGU hosts only; a redirect that leaves OVGU (or lands on a path
  the final host's robots.txt forbids) is dropped, and links are resolved against
  the final URL.
* **English mirrors:** a page and its English copy (`/en/…` path segment or
  `?lang=en`) count as one page; only the first one found is fetched (the German
  one when the Studentenwerk sitemap lists both).

## Limits

| Setting | Value |
| --- | --- |
| OVGU page ceiling (`--max-pages`) | 350 by default (a smoke-test size); ~2000 for full coverage |
| OVGU depth / fan-out | 3 hops from a seed / 15 new links per page |
| OVGU area quotas | central 200 · student services 100 · library 100 · each faculty 100 · medicine 200 (1,400 total) |
| Studentenwerk ceiling (`--max-pages`) | 350 — pages first, news posts after; tag/category archives skipped |

When the ceiling is below the quotas' total, every area's quota is scaled down
by the same factor (350 of 1,400 → a quarter each), so all areas — every
faculty included — get their share.

## Output

One JSON record per page in `ingestion/data/raw/web/ovgu/` and
`ingestion/data/raw/web/studentenwerk/` (gitignored, like all of
`ingestion/data/`), named by the first 16 hex digits of the URL's SHA-256:

```json
{
  "url": "https://www.ovgu.de/studium/studiengaenge.html",
  "target_area": "central_academics",
  "text": "Studiengänge an der Otto-von-Guericke-Universität Magdeburg…",
  "content_hash": "a1c2d3e4f5a6b7c8…",
  "fetched_at": "2026-09-18T14:30:00Z",
  "last_seen": "2026-10-04T01:12:09Z"
}
```

* `content_hash` — SHA-256 of the extracted text. A re-run leaves the text and
  hash of an unchanged page alone, so a downstream embedding job can re-embed
  only records whose hash changed.
* `fetched_at` — when this version of the text was first fetched.
* `last_seen` — the last run that found the page. After a full crawl, records
  whose `last_seen` didn't advance belong to pages that are gone; drop them
  instead of serving stale facts (old opening hours, renamed services).

## Scheduling

Every other Sunday at 01:00, off-peak:

```cron
0 1 1-7,15-21 * 0 cd /path/to/Imidillo && python ingestion/web/crawl_ovgu_web.py --max-pages 2000 >> logs/ovgu_crawl.log 2>&1 && python ingestion/web/crawl_studentenwerk.py >> logs/studentenwerk_crawl.log 2>&1
```

## Next step: retrieval (not built yet)

The crawlers stop at the JSON records. To reach the assistant they still need:
chunking (≈300–500 tokens, ~50 overlap, `url` + `target_area` kept as chunk
metadata), multilingual embeddings (the pages are mostly German), a vector
store, and an MCP tool the agent can call that returns passages with their
source URL and date — so answers cite the page instead of guessing.
